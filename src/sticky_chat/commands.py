"""One function per subcommand."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
import uuid

from .agents import (
    AGENTS,
    CLAUDE,
    DEFAULT_AGENT,
    SHELL,
    Agent,
    agent_named,
    installed_agents,
    known_name,
    require_agent,
    unix_time,
)
from .clipboard import to_clipboard
from .config import (
    DEFAULT_SIDEBAR_WIDTH,
    FOCUS_STYLE,
    client_area,
    count_rows,
    fit_windows,
    install_hooks,
    pin_clients,
    prime_rows,
    room_for_new_windows,
    use_client_size,
    virtual_window,
    write_config,
)
from .placement import (
    CONTEXT_ROWS,
    LANDMARK_WINDOW,
    find_landmark,
    in_prompt_box,
    parse_view,
    placements,
)
from .sandbox import (
    BUILD_ROOM,
    BWRAP,
    DEFAULT_IMAGE,
    FENCES,
    NETWORK_FS,
    OFF,
    PROJECT_NAME,
    SHARED_NAME,
    _same_disk,
    agent_home,
    apply_net,
    asked_for,
    box_jobs,
    box_of,
    branch_recipe,
    build_hint,
    build_image,
    carry_history,
    default_fence,
    disk_of,
    dockerfile_path,
    elsewhere,
    engine_named,
    fence_choices,
    fence_named,
    fence_notes,
    fenced_by,
    filesystem_of,
    follow_project,
    gpu_note,
    grant,
    granted,
    home_of,
    ids_unset,
    image_built,
    image_for,
    image_name,
    inner_command,
    installed_packages,
    is_project_image,
    kept_image,
    linked_places,
    make_home,
    move_store,
    net_items,
    net_of,
    net_on,
    one_uid,
    own_items,
    package_items,
    packages,
    project_image,
    project_images,
    reach,
    refence,
    rejoin,
    remember,
    remembered,
    requests_for,
    revoke,
    runs_in_image,
    set_attribution,
    set_net,
    set_packages,
    set_shm,
    settle,
    shm_items,
    shm_setting,
    split_command,
    stop_gates,
    store_candidates,
    store_notes,
    store_on_network,
    store_place,
    store_room,
    store_target,
    suggested_fence,
    tag_image,
    try_out,
    unavailable,
    unreachable,
    use_project_image,
    valid_shm,
    warm_up,
    what_to_do,
)
from .sidebar import AUTO_FOREVER, AUTO_STEP, prefill, press_enter
from .store import (
    Store,
    agent_of,
    claude_pane,
    conversations_open,
    in_tab_order,
    known_windows,
    last_run,
    launched_as,
    names_a_session,
    open_store,
    private_dir,
    record_window,
    resolve_project,
    session_dir,
    session_named,
    sidebar_showing,
    tab_pane,
    tabs_showing,
    windows_dir,
    with_words,
    without_session,
)
from .tmux import SESSION_NAME, Tmux, no_floating_panes
from .util import (
    BOLD,
    CLOCK_HIT,
    COL_COMMITTED,
    COL_PENDING,
    DIM,
    RESET,
    RESET_ROWS,
    STATE_HOME,
    complete_path,
    die,
    log_line,
    prompt_line,
    reset_time,
    self_path,
    shell_quote,
    terminal_size,
    terminal_width,
    truncate,
    visible,
    when_to_send,
    wrap,
)


def leave_copy_mode(tm: Tmux, pane: str, args) -> None:
    """Drop out of copy mode, but only if you were at the live prompt.

    Taking a note while scrolled back means you are reading; jumping to the
    bottom would lose your place, and the highlight is the marker for where
    you were. At the bottom there is nothing to lose, so get out of the way
    and let the next keystroke reach Claude.
    """
    if getattr(args, "scroll", None):
        return
    tm.ok("send-keys", "-X", "-t", pane, "cancel")


def nudge(tm: Tmux, pane: str | None, store: Store | None = None) -> None:
    """Tell the sidebar its notes changed instead of leaving it to notice.

    The notes file is the sidebar's only source of truth and it finds a
    change by looking at the timestamp, once a tick. Saying so here means
    the note appears at once. Nothing depends on the signal arriving: the
    file is right either way, and the sidebar reads it eventually.

    A note taken from a plain shell has no pane to ask, so the sidebars are
    asked instead which of them is showing this store.
    """
    pid = sidebar_pid(tm, pane) if pane else ""
    if not pid.isdigit() and store is not None:
        pid = sidebar_showing(tm, directory=store.dir)[1]
    if not pid.isdigit():
        return
    try:
        os.kill(int(pid), signal.SIGUSR1)
    except OSError:
        pass                              # gone, or not ours to signal


def sidebar_pid(tm: Tmux, pane: str) -> str:
    """The process drawing the sidebar beside this pane, asked of tmux.

    Not the `@sticky_sidebar_pid` option: that is a number remembered from
    when a sidebar started, and nothing clears it when one goes. The system
    reuses pids, and SIGUSR1 to a process that never asked for it is a
    process killed - so the pid comes from tmux, which only reports panes
    that exist.
    """
    role, partner = tm.formats((pane, "#{@sticky_role}"),
                               (pane, "#{@sticky_partner}"))
    side = pane if role.strip() == "sidebar" else partner.strip()
    if not side:
        return ""
    return tm.fmt(side, "#{pane_pid}").strip()


def open_prompt(tm: Tmux, command: list[str], pane: str | None,
                height: str = "30%") -> str:
    """Put a prompt on screen as a floating pane. Returns its pane id.

    A floating pane rather than a popup, because a popup is not a pane. tmux
    hands every mouse event to the popup and drops the ones that land outside
    it - `popup_key_cb` returns 0 for those - so nothing can tell that you
    clicked away: not a binding, not a hook, not the popup itself. A floating
    pane sits over the layout in the same way and is still a pane, so
    clicking off it is an ordinary change of active pane, which
    `window-pane-changed` reports and `cmd_sweep` acts on.

    It does not block either. The pane runs on its own, and whatever the
    prompt has to do when it is finished, it does itself.
    """
    made = ["new-pane", "-x", "70%", "-y", height, "-X", "15%", "-Y", "30%",
            "-P", "-F", "#{pane_id}"]
    if pane:
        made += ["-t", pane]
    made.append(" ".join(shell_quote(c) for c in command))
    try:
        where = tm.run(*made).strip()
    except RuntimeError as exc:
        # tmux's own words for a missing command are `unknown command:
        # new-pane`, which is true and points nowhere. The version is what
        # it comes down to, said in terms of the fix.
        raise RuntimeError(no_floating_panes(tm) or str(exc)) from exc
    if where:
        # What marks it for the sweep that closes it when you click away.
        tm.ok("set-option", "-p", "-t", where, "@sticky_role", "note")
        if pane:
            # And what lets a command run from in here find its way home.
            tm.ok("set-option", "-p", "-t", where, "@sticky_partner", pane)
            store = tm.option(pane, "@sticky_store")
            if store:
                tm.ok("set-option", "-p", "-t", where, "@sticky_store", store)
    return where


def stay_open(tm: Tmux | None) -> None:
    """Keep the prompt this runs in on screen though you click away.

    A prompt is closed by a click anywhere else, which is right for a
    question and wrong for minutes of work: a build stopped by a stray
    click is a build to start again. The sweep closes panes marked as a
    prompt, so the mark is what is changed, and only on a pane that has it.
    """
    here = os.environ.get("TMUX_PANE", "")
    if not tm or not here:
        return
    if tm.fmt(here, "#{@sticky_role}").strip() == "note":
        tm.ok("set-option", "-p", "-t", here, "@sticky_role", "working")


def cmd_add(args) -> int:
    tm = Tmux(args.socket)
    quote = args.text if args.text is not None else sys.stdin.read()
    quote = quote.rstrip("\n")
    if not quote.strip():
        die("empty selection, nothing to annotate")
    # Into tmux's buffer, for middle-click, and no further: the bindings
    # pipe the selection here rather than copy it, so the system clipboard
    # is only ever reached by C-c.
    if getattr(args, "socket", None):
        try:
            tm.run("load-buffer", "-", input_text=quote)
        except RuntimeError:
            pass

    pane = args.pane
    agent = agent_of(tm, pane)
    project = resolve_project(tm, pane, args.project)
    store = open_store(tm, pane, project, args.store)

    rows: list[str] = []
    before: list[str] = []
    after: list[str] = []
    landmark = None
    abs_line = args.sy
    span = 1

    if pane and tm.pane_exists(pane):
        # The binding passes the history size as it was when the selection was
        # made; querying it now would race with output arriving in between.
        history = (args.hsize if getattr(args, "hsize", None) is not None
                   else int(tm.fmt(pane, "#{history_size}") or 0))
        cursor_abs = None
        try:
            cursor_abs = history + int(tm.fmt(pane, "#{cursor_y}") or 0)
        except (RuntimeError, ValueError):
            pass
        sy, ey = args.sy, args.ey
        sx, ex = args.sx, args.ex
        if (sy, sx) > (ey, ex):
            sy, ey, sx, ex = ey, sy, ex, sx
        abs_line, span = sy, max(1, ey - sy + 1)
        rel_start, rel_end = sy - history, ey - history
        rows = tm.capture(pane, rel_start, rel_end)
        before = tm.capture(pane, max(-history, rel_start - CONTEXT_ROWS),
                            rel_start - 1)
        after = tm.capture(pane, rel_end + 1, rel_end + CONTEXT_ROWS)
        lookback = tm.capture(pane, max(-history, rel_start - LANDMARK_WINDOW),
                              rel_start - 1)
        landmark = find_landmark(lookback, agent)

        # A mouse drag over your own prompt is a plain selection: the text
        # is in the paste buffer already, so there is nothing left to do.
        if args.auto and in_prompt_box(ey, cursor_abs, agent):
            leave_copy_mode(tm, pane, args)
            return 0
    else:
        rows = quote.split("\n")
        span = len(rows)

    if not rows:
        rows = quote.split("\n")

    joined = "\n".join(rows)
    note = {
        "id": hashlib.sha256(
            f"{time.time()}{quote}{abs_line}".encode()).hexdigest()[:8],
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "status": "pending",
        "note": args.note or "",
        "quote": quote,
        "rows": rows,
        "sx": args.sx,
        "ex": args.ex,
        "partial": quote.strip() != joined.strip(),
        "before": before,
        "after": after,
        "landmark": landmark,
        "abs_line": abs_line,
        "pane": pane or "",             # a row means nothing in another pane
        "anchor_abs": abs_line,
        "span": span,
        "committed_at": None,
    }

    notes = store.load()
    notes.append(note)
    store.save(notes)

    if args.note:
        print(note["id"])
        nudge(tm, pane, store)
        if pane:
            leave_copy_mode(tm, pane, args)
        return 0

    # Ask for the note text beside the selection that made it.
    self_cmd = [self_path(), "note", note["id"],
                "--project", project, "--store", store.dir]
    if args.socket:
        self_cmd += ["--socket", args.socket]
    if pane:
        self_cmd += ["--pane", pane]
    try:
        open_prompt(tm, self_cmd, pane)
    except RuntimeError as exc:
        # Told on the message line: this runs from copy-pipe, which throws
        # away whatever is printed, so a drag that went nowhere looked
        # like the terminal's own selection and nothing else.
        tell(tm, getattr(args, "client", None),
             f"could not open the prompt: {exc}. Note {note['id']} is saved "
             f"without text; `sticky-chat note {note['id']}` asks for it")
        return 1
    if pane:
        leave_copy_mode(tm, pane, args)
    return 0


def cmd_note(args) -> int:
    tm = Tmux(args.socket)
    store = Store(args.project or os.getcwd(), directory=args.store)
    notes = store.load()
    note = next((n for n in notes if n["id"] == args.id), None)
    if note is None:
        die(f"no note {args.id}")

    width = terminal_width()
    title = "Edit note" if args.edit else "Sticky note"
    hint = ("Enter saves \u00b7 C-s sends \u00b7 alt-enter sends and enters"
            "\u00b7 C-c copies")
    print(f"{BOLD}{title}{RESET}  {DIM}{hint}{RESET}\n")
    for row in note["quote"].split("\n")[:8]:
        print(f"  {DIM}{truncate(row, width - 4)}{RESET}")
    print()
    before = note["note"]

    def keep(typed: str) -> None:
        """Save what was typed when the prompt is closed from outside.

        Clicking away closes the pane, which arrives here as SIGHUP - so
        without this the note would go with it. Empty means nothing was
        meant: an untouched note is taken back rather than left as a blank
        row.
        """
        text = typed.strip()
        if text:
            store.update(args.id, note=text)
        elif not args.edit:
            store.remove(args.id)
        nudge(tm, getattr(args, "pane", None), store)

    def done(handover: bool) -> int:
        """Say the notes changed, and hand over when there is one to send.

        The prompt runs in a pane of its own now, so whatever used to happen
        after the prompt returned has to happen here instead - there is no
        longer anything waiting on it.
        """
        pane = getattr(args, "pane", None)
        nudge(tm, pane, store)
        if handover and pane:
            partner = tm.option(pane, "@sticky_partner")
            if partner:
                tm.ok("select-pane", "-t", partner)
        return 0

    outcome, typed = prompt_line("note> ", before if args.edit else "",
                                 on_hangup=keep)
    text = typed.strip()

    if outcome in ("send", "send_now"):
        # Save it and hand the batch over without the trip through the
        # sidebar: C-s here is `s` there and Alt-Enter is `S`, from where you
        # are already typing. C-S would have been the obvious second key, but
        # a terminal sends the same byte for it as for C-s.
        if text:
            store.update(args.id, note=text, status="pending",
                         committed_at=None)
        elif not args.edit:
            store.remove(args.id)
        send = [self_path(), "commit", "--quiet"]
        if args.socket:
            send += ["--socket", args.socket]
        if getattr(args, "pane", None):
            send += ["--pane", args.pane]
        if outcome == "send_now":
            send.append("--send")
        subprocess.run(send, capture_output=True, text=True)
        return done(False)
    if outcome == "copy":                  # the selection was the point
        to_clipboard(note["quote"], getattr(args, "socket", "") or "",
                     getattr(args, "client", "") or "")
        if not args.edit:
            store.remove(args.id)
        return done(False)
    if outcome == "cancel":
        if args.edit:
            return done(False)             # leave the note exactly as it was
        if not text:
            store.remove(args.id)          # nothing typed: nothing meant
            return done(False)
        # Something was typed, so keep it struck out rather than throw it
        # away; clicking its [x] in the sidebar brings it back.
        store.update(args.id, note=text, deleted=True)
        return done(False)
    if not text:
        store.remove(args.id)
        return done(False)
    fields = {"note": text}
    if args.edit and text != before.strip() and note["status"] == "committed":
        # Changed after being sent: it has to go out again.
        fields.update(status="pending", committed_at=None)
    store.update(args.id, **fields)
    # Saved: the next thing you are likely to want is to send it, so hand
    # over to the sidebar where s and S do that.
    return done(True)


# ------------------------------------------------------------------- commit


def render_commit(note: dict) -> str:
    lines = note["quote"].split("\n")
    text = note["note"].strip()
    if len(lines) == 1:
        return f"{lines[0].strip()} - {text}"
    body = "\n".join("> " + line.rstrip() for line in lines)
    return f"{body}\n- {text}"


def expand_paste(tm: Tmux, pane: str, agent: Agent = CLAUDE) -> None:
    """Undo Claude's folding of a long paste into "[Pasted text #1 +N lines]".

    Anything over three lines is shown as a placeholder, which hides the very
    thing you are about to send. Claude's own hint under it says to paste
    again to expand, and a second paste replaces the placeholder with the
    text. Detect rather than guess the threshold, so this keeps working if it
    ever moves.

    An agent whose profile describes no such placeholder is left alone: a
    second paste into one that never folded would send the block twice.
    """
    if agent.paste_placeholder is None:
        return
    for _ in range(3):
        time.sleep(0.2)
        try:
            height = int(tm.fmt(pane, "#{pane_height}") or 0)
            # Only the prompt box, never the transcript above it: a
            # conversation that discusses the placeholder would otherwise look
            # like a placeholder, and the block would be pasted again and
            # again.
            shown = "\n".join(tm.capture(
                pane, max(0, height - agent.prompt_box_rows), height - 1))
        except (RuntimeError, ValueError):
            return
        if not agent.paste_placeholder.search(shown):
            return
        tm.ok("paste-buffer", "-p", "-b", "sticky", "-t", pane)


def ask_when(tm: Tmux, pane: str | None) -> str:
    """Ask when the batch should go. "" means cancelled: nothing is set.

    The line starts filled in with what the agent itself said about its
    limit, read off the pane the notes were taken in - `reset_time` is
    where that reading is done, and why getting it wrong costs nothing. A
    time that cannot be read is said so on the spot with what you typed
    still there to correct, which is how the project prompt does it.
    """
    guess = ""
    if pane:
        try:
            # Joined, because the longest of these notices is wider than
            # a pane with a sidebar beside it: unwrapped, the word "limit"
            # and the time it is about land on different rows and neither
            # half is a notice on its own. And a little history as well as
            # the screen, because opening the sidebar narrows the pane -
            # tmux reflows it, and the first half of something printed
            # before that has been pushed above the top row.
            #
            # `reset_time` takes the last rows of what comes back that have
            # anything on them: a pane with room to spare ends in blanks.
            height = int(tm.fmt(pane, "#{pane_height}") or 0)
            guess = reset_time(tm.capture(pane, -RESET_ROWS, height - 1,
                                          joined=True))
        except (RuntimeError, ValueError):
            guess = ""                   # a pane gone: still worth asking
    print(f"{BOLD}Send later{RESET}  {DIM}Enter sets it \u00b7 Esc "
          f"cancels{RESET}\n")
    print(f"{DIM}  4h \u00b7 90m \u00b7 8pm \u00b7 00:32 \u00b7 "
          f"2026-09-16 00:32{RESET}")
    if guess:
        print(f"{DIM}  the pane says the limit resets at {guess}{RESET}")
    set_for = (tm.option(pane, "@sticky_send_at") if pane else "")
    set_for = set_for.partition(":")[0]
    if set_for.replace(".", "", 1).isdigit():
        # The only way to call one off without leaving the tab, so the
        # word is said where it is needed and nowhere else.
        print(f"{DIM}  cancel calls off the one set for "
              f"{time.strftime('%H:%M', time.localtime(float(set_for)))}"
              f"{RESET}")
    print()

    text = guess
    while True:
        outcome, typed = prompt_line("send at> ", text)
        if outcome != "save":
            return ""                    # Esc, and anything but Enter
        text = typed.strip()
        if not text:
            return ""
        if text.lower() == "cancel" or when_to_send(text):
            return text
        print(f"{DIM}cannot read a time from {text!r}{RESET}\n")


def cmd_commit(args) -> int:
    tm = Tmux(args.socket)
    pane = claude_pane(tm, args.pane)
    store = open_store(tm, args.pane, args.project,
                       getattr(args, 'store', None))
    notes = store.load()

    # `t` in the sidebar, in two steps, the way the project prompt is: this
    # one opens a pane, and what runs in it is this same command with the
    # other flag. A key binding has no terminal of its own to ask on.
    if getattr(args, "ask_at", False):
        command = [self_path(), "commit", "--ask-at-here"]
        for flag, value in (("--socket", args.socket), ("--pane", pane),
                            ("--project", args.project),
                            ("--store", getattr(args, "store", None))):
            if value:
                command += [flag, value]
        if getattr(args, "to_tab", None):
            # Where it goes is asked here, not in there: the prompt is
            # about when, and a flag accepted and quietly dropped is worse
            # than one that was never taken.
            command += ["--to-tab", str(args.to_tab)]
        try:
            # Taller than the note prompt's default, because this one has
            # a line of shapes and a line of where the guess came from
            # above the line you type on.
            open_prompt(tm, command, pane, "40%")
        except RuntimeError as exc:
            # 0, said or not: run-shell answers a 1 with its own `returned
            # 1`, over the top of the message that says why.
            tm.ok("display-message", f"sticky: could not open the prompt: {exc}")
            return 0
        return 0

    # Later, rather than now. The deadline lives on the pane, so it
    # survives the sidebar being restarted and dies with the tab it belongs
    # to; the sidebar is what watches the clock, being the one thing here
    # that is already awake and already has a select timeout to cap.
    asked = getattr(args, "ask_at_here", False)
    said = ask_when(tm, pane) if asked else getattr(args, "at", None)
    if said:
        def told(message: str) -> int:
            """Say what was done, where it will be read.

            The prompt's pane closes as this returns, so anything printed
            there goes with it: from in here the answer belongs on the
            status line. The sidebar says the rest for as long as it is
            true: a row naming what is going and how long until it, and
            `↳ at HH:MM` in the footer.
            """
            if asked:
                tm.ok("display-message", f"sticky: {message}")
            elif not args.quiet:
                print(f"sticky: {message}")
            return 0

        if said.strip().lower() == "cancel":
            tm.ok("set-option", "-p", "-u", "-t", pane, "@sticky_send_at")
            nudge(tm, pane, store)
            return told("not sending on a timer any more")
        when = when_to_send(said)
        if not when:
            die(f"cannot read a time from {said!r}: try 4h, 90m, 8pm, "
                f"00:32 or 2026-09-16 00:32")
        waiting = [n for n in notes if n["status"] == "pending"
                   and n["note"].strip() and not n.get("deleted")]
        tm.ok("set-option", "-p", "-t", pane, "@sticky_send_at",
              f"{when:.0f}:{getattr(args, 'to_tab', None) or ''}")
        nudge(tm, pane, store)
        return told(
            f"{len(waiting)} note(s) will go at "
            f"{time.strftime('%H:%M on %a %d %b', time.localtime(when))}")
    if asked:
        return 0                          # Esc: no timer, nothing changed

    # Where the notes are read from and where they are handed to are two
    # different questions. Normally the same tab answers both; `--to-tab`
    # says the notes were taken here and belong over there - a shell you
    # were reading output in, handed to whichever agent should see it.
    target = pane
    wanted = getattr(args, "to_tab", None)
    if wanted:
        target = tab_pane(tm, wanted)
        if not target:
            message = f"no agent in tab {wanted}"
            if getattr(args, "client", None):
                tm.ok("display-message", "-c", args.client,
                      f"sticky: {message}")
            print(f"sticky: {message}", file=sys.stderr)
            return 1

    if pane and tm.pane_exists(pane):
        try:
            placements(tm, pane, notes)
        except RuntimeError:
            pass

    pending = [n for n in notes if n["status"] == "pending"
               and n["note"].strip() and not n.get("deleted")]
    if not pending:
        print("sticky: nothing pending", file=sys.stderr)
        return 0
    pending.sort(key=lambda n: n.get("abs_line", 0))

    text = "\n\n".join(render_commit(n) for n in pending)
    if not args.quiet:          # a key binding's stdout lands in the pane
        print(text)

    if not args.no_paste and target and tm.pane_exists(target):
        fd, tmp = tempfile.mkstemp(prefix="sticky-commit-")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
            # Reading back is over the moment you send: leave copy mode, or
            # the block would land in a prompt you cannot see.
            tm.ok("send-keys", "-X", "-t", target, "cancel")
            # You end up at the prompt it went to, which is where the
            # answer is going to appear - another tab included. First, not
            # last: seeing the Enter through can take a couple of seconds
            # when the agent is busy, and for that long the keyboard was
            # still the sidebar's - an Enter pressed to help did nothing,
            # and only a letter or a space, which the sidebar passes on,
            # got across.
            tm.ok("select-pane", "-t", target)
            tm.run("load-buffer", "-b", "sticky", tmp)
            tm.run("paste-buffer", "-p", "-b", "sticky", "-t", target)
            expand_paste(tm, target, agent_of(tm, target))
            tm.ok("delete-buffer", "-b", "sticky")
            if args.send:
                time.sleep(0.15)      # let Claude take the bracketed paste in
                press_enter(tm, target, text)
        finally:
            os.unlink(tmp)

    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    ids = {n["id"] for n in pending}
    for note in notes:
        if note["id"] in ids:
            note["status"] = "committed"
            note["committed_at"] = stamp
    store.save(notes)
    nudge(tm, pane, store)
    return 0


def cmd_uncommit(args) -> int:
    """Unmark a batch: the notes go back to pending, ready to send again.

    Nothing is taken back from Claude - the block is already in its prompt,
    and if you pressed Enter it has already been read. This is for when the
    send did not land: you cleared the prompt, or the paste went astray, and
    the notes are marked as gone when they never went. It fixes the marks.
    """
    tm = Tmux(args.socket)
    store = open_store(tm, args.pane, args.project,
                       getattr(args, 'store', None))
    notes = store.load()
    committed = [n for n in notes if n["status"] == "committed"]
    if not committed:
        print("sticky: nothing is marked as sent", file=sys.stderr)
        return 0

    if args.id:
        wanted = {n["id"] for n in committed if n["id"] in set(args.id)}
    elif args.all:
        wanted = {n["id"] for n in committed}
    else:
        # the last send: every note that carries the newest timestamp
        newest = max(n.get("committed_at") or "" for n in committed)
        wanted = {n["id"] for n in committed
                  if (n.get("committed_at") or "") == newest}
    if not wanted:
        die("no committed note with that id")

    for note in notes:
        if note["id"] in wanted:
            note["status"] = "pending"
            note["committed_at"] = None
    store.save(notes)
    nudge(tm, args.pane, store)
    if not args.quiet:
        print(f"sticky: {len(wanted)} note(s) pending again")
    return 0


# --------------------------------------------------------------------- list


def cmd_list(args) -> int:
    tm = Tmux(args.socket)
    store = open_store(tm, args.pane, args.project,
                       getattr(args, 'store', None))
    notes = store.load()
    if not args.all:
        notes = [n for n in notes if n["status"] == "pending"]
    if not notes:
        print("(no notes)")
        return 0
    width = terminal_width()
    for note in sorted(notes, key=lambda n: n.get("abs_line", 0)):
        colour = COL_COMMITTED if note["status"] == "committed" else COL_PENDING
        head = note["quote"].split("\n")[0].strip()
        extra = f" (+{note['span'] - 1} rows)" if note["span"] > 1 else ""
        print(f"{colour}{note['id']}{RESET} {DIM}{truncate(head, width - 30)}"
              f"{extra}{RESET}")
        print(f"         {note['note']}")
    return 0


def cmd_rm(args) -> int:
    tm = Tmux(args.socket)
    store = open_store(tm, args.pane, args.project,
                       getattr(args, 'store', None))
    if not store.remove(args.id):
        die(f"no note {args.id}")
    nudge(tm, args.pane, store)
    return 0


def cmd_clear(args) -> int:
    tm = Tmux(args.socket)
    store = open_store(tm, args.pane, args.project,
                       getattr(args, 'store', None))
    notes = store.load()
    keep = [n for n in notes if n["status"] != "committed"] if args.committed else []
    store.save(keep)
    nudge(tm, args.pane, store)
    print(f"removed {len(notes) - len(keep)} note(s)")
    return 0


def cmd_place(args) -> int:
    tm = Tmux(args.socket)
    pane = claude_pane(tm, args.pane)
    if not pane:
        die("need --pane")
    store = open_store(tm, pane, args.project,
                       getattr(args, 'store', None))
    result = placements(tm, pane, store.load())
    print(json.dumps([
        {"id": p["id"], "row": p["row"], "match": p["match"],
         "status": p["note"]["status"], "note": p["note"]["note"],
         "quote": p["note"]["quote"]}
        for p in result], indent=1, ensure_ascii=False))
    return 0


def pane_env(agent: Agent) -> list[str]:
    """The `-e NAME=VALUE` arguments a new agent pane is opened with.

    Two kinds. What the agent is told about the tmux around it comes from
    its profile - Claude reads the session and the prefix, so that it leaves
    our key alone - and an agent that asks for nothing gets nothing. The
    STICKY_ variables are ours: a test run or a --local checkout sets them,
    and a pane started without them would write its notes somewhere else.
    """
    env: list[str] = []
    for name, value in agent.env:
        env += ["-e", f"{name}={value}"]
    for var in ("STICKY_HOME", "STICKY_LOCAL"):
        if os.environ.get(var):
            env += ["-e", f"{var}={os.environ[var]}"]
    return env


def open_sidebar(tm: Tmux, binary: str, left: str, project: str,
                 width: int, store_dir: str | None = None) -> str:
    """Split a sidebar beside `left` and wire the two panes together."""
    command = [binary, "sidebar", "--pane", left, "--project", project,
               "--socket", tm.socket]
    if store_dir:
        command += ["--store", store_dir]
    sidebar_cmd = " ".join(shell_quote(c) for c in command)
    right = tm.run("split-window", "-h", "-d", "-l", str(width),
                   "-t", left, "-c", project, "-P", "-F", "#{pane_id}",
                   sidebar_cmd).strip()
    tm.set_option(left, "@sticky_role", "claude")
    tm.set_option(left, "@sticky_partner", right)
    tm.set_option(left, "@sticky_project", project)
    tm.set_option(right, "@sticky_role", "sidebar")
    # Which pane the keyboard is in is otherwise a single column of border,
    # easy to lose. tmux paints a pane's own ground for us - empty rows and
    # all - and `window-active-style` on this one pane means it does it
    # exactly while the sidebar is the pane you are typing in. A grey rather
    # than something brighter or darker, so that it reads as a difference on
    # a dark ground and on a light one; `@sticky_focus_style` in user.conf
    # overrides it, and an empty value turns it off.
    style = tm.run("show-options", "-gqv", "@sticky_focus_style").strip()
    if style != "off":
        tm.ok("set-option", "-p", "-t", right, "window-active-style",
              style or FOCUS_STYLE)
    tm.set_option(right, "@sticky_width", str(width))
    tm.set_option(right, "@sticky_partner", left)
    tm.set_option(right, "@sticky_project", project)
    if store_dir:
        tm.set_option(left, "@sticky_store", store_dir)
        tm.set_option(right, "@sticky_store", store_dir)
    return right


def tab_index(tm: Tmux, pane: str) -> int | None:
    """Which tab a pane is in, as a number, or None if it cannot be asked.

    Recorded so that a set of tabs put back by `resume` comes back in the
    order it sat in rather than the order it was last touched. A number
    rather than a name: two tabs on one project have the same name, and the
    number is also what you press in the sidebar to send notes to it.
    """
    try:
        said = tm.fmt(pane, "#{window_index}").strip()
    except RuntimeError:
        return None
    return int(said) if said.isdigit() else None


def mark_launch(tm: Tmux, pane: str, agent: Agent, launched: float,
                known: str = "") -> None:
    """Tell the pane when it started, so its id can be found later.

    Only for a profile whose id is its own to choose: an agent we hand an id
    to has nothing to discover, and this is the difference between one tmux
    call and none on the path every Claude tab takes. The launch time is
    recorded rather than inferred because it is what keeps yesterday's
    transcript out - a file older than the tab is somebody else's
    conversation - and `#{pane_start_time}` is not a format tmux has.

    `known` is an id already learned, carried over when a tab is reopened, so
    that the sidebar goes looking only where nothing has been found yet.
    """
    if not agent.can_discover:
        return
    tm.set_option(pane, "@sticky_launched", repr(launched))
    if known:
        tm.set_option(pane, "@sticky_agent_session", known)


def cmd_fork(args) -> int:
    """Branch the conversation into a new tab, carrying the open notes over.

    The agent replays the transcript into a fresh conversation - Claude with
    `--continue --fork-session`, codex with `codex fork --last` - and the
    fork gets its own copy of whatever was still pending, so asking there
    does not mark anything answered back here.

    Here they are struck out. Carrying a question to a fork is a way of
    saying it belongs over there, and two tabs both holding it pending is
    two places to answer it and one of them wrong. Struck rather than
    removed, because striking is a thing you can undo: `x` on the row
    brings one back if the fork was not where it belonged after all.
    """
    tm = Tmux(args.socket)
    source = claude_pane(tm, args.pane)
    if not source:
        die("run this from a sticky window, or pass --pane")
    agent = agent_of(tm, source)
    if not agent.can_fork:
        # Without a way to branch the conversation, a "fork" would be an
        # empty tab wearing the notes of one that is still talking. Say so
        # rather than open that.
        message = (f"{agent.label} cannot branch a conversation, so there "
                   f"is no fork to make; C-g c opens a new tab")
        if args.client:
            tm.ok("display-message", "-c", args.client, f"sticky: {message}")
        die(message)
    project = resolve_project(tm, source, args.project)
    origin = open_store(tm, source, project)

    carried = [dict(note, status="pending", committed_at=None)
               for note in origin.load()
               if note["status"] == "pending" and not note.get("deleted")
               and note["note"].strip()]

    inherited = launched_as(tm, source, agent)
    # The fork is a new conversation, so it needs an id of its own rather
    # than the one the original was started with - when the agent takes one.
    # An agent that names its own conversations is handed nothing, and the
    # branch it makes is remembered under a key of ours, exactly as a tab
    # told to continue without being told which conversation.
    base = without_session(inherited, agent)
    session = str(uuid.uuid4()) if agent.names_sessions else ""
    words = list(agent.fork_flags)
    if session:
        words += [agent.session_flag, session]
    command = with_words(base, words, agent)
    key = session or f"tab-{uuid.uuid4().hex[:12]}"

    # Its notes hang off its own id, like any other conversation's, so
    # resuming the fork later comes back to the copy rather than to the
    # notes it was cut from.
    fork_dir = session_dir(project, key)
    fork = Store(project, directory=fork_dir)
    fork.save(carried)

    # A fork of a tall window should be tall too, or its notes would sit at a
    # different offset from the ones they were copied from.
    rows = tm.fmt(source, "#{@sticky_virtual_rows}")
    virtual = int(rows) if rows.strip().isdigit() else 0
    launch = prime_rows(command, virtual) if virtual else command

    name = os.path.basename(project.rstrip("/")) or "root"
    env = pane_env(agent)
    launched = time.time()              # before the pane, as in `open_tab`
    left = tm.run("new-window", "-d", "-t", f"{SESSION_NAME}:",
                  "-n", f"{name}-fork",
                  "-c", project, *env, "-P", "-F", "#{pane_id}",
                  launch).strip()
    if not tm.pane_exists(left):
        if args.client:
            tm.ok("display-message", "-c", args.client,
                  f"sticky: {command} exited immediately")
        die(f"the command exited immediately: {command}")

    width = tm.option(source, "@sticky_width") or str(DEFAULT_SIDEBAR_WIDTH)
    # Set before the sidebar starts, not after: the first thing it does is
    # ask the pane which agent this is, and a sidebar that asked too early
    # draws the whole tab as the default one.
    # What a tab opened from this one should repeat: the branch has already
    # happened, and cutting a second copy of the transcript is nobody's idea
    # of "another tab like this one".
    tm.set_option(left, "@sticky_agent_cmd",
                  with_words(base, [agent.session_flag, session], agent)
                  if session else base)
    mark_fenced(tm, left, base)
    tm.set_option(left, "@sticky_session", key)
    tm.set_option(left, "@sticky_agent", agent.name)
    # On the window, not the pane: the status line resolves a format
    # against whichever pane is active, and half of a sticky window is
    # the sidebar.
    tm.ok("set-option", "-w", "-t", left, "@sticky_mark", agent.mark)
    count_rows(tm)      # the tab is an agent tab as of now
    # A branch is a new conversation with a new id, and on an agent that
    # names its own it is exactly the id we do not have - so a fork looks for
    # one the same way a fresh tab does.
    mark_launch(tm, left, agent, launched)
    open_sidebar(tm, self_path(), left, project, int(width), fork_dir)

    # The notes went with the fork, so here they are struck out rather than
    # left standing. Two tabs both holding the same question pending is two
    # places to answer it and one of them wrong, and what a fork is for is
    # asking it over there. Struck rather than removed because striking is
    # a thing you can undo: `x` on the row brings one back if the fork was
    # not where it belonged after all.
    if carried:
        moved = {note["id"] for note in carried}
        notes = origin.load()
        for note in notes:
            if note["id"] in moved:
                note["deleted"] = True
        origin.save(notes)
        nudge(tm, source)
    # And what `resume` re-runs. Claude's whole line is kept because
    # `resume_command` drops the branch words from it and asks for the id
    # instead; with no id to ask for there is nothing to drop them by, so
    # they are dropped here rather than at every restart from now on.
    record_window(key, project=project,
                  command=command if session else base, store=fork_dir,
                  continued=not session,
                  width=int(width), virtual_rows=virtual, agent=agent.name,
                  name=f"{name}-fork", index=tab_index(tm, left))

    window = tm.fmt(left, "#{session_name}:#{window_index}")
    if virtual:
        virtual_window(tm, window, virtual)
    if args.client:
        tm.ok("switch-client", "-c", args.client, "-t", window)
    else:
        tm.ok("switch-client", "-t", window)
    if not args.quiet:
        print(f"{left} {fork_dir}")
    return 0


def jump_to_note(tm: Tmux, claude: str, note: dict, client: str | None) -> int:
    """Scroll the Claude pane to the text a note was taken from.

    Absolute line numbers do not move as output is appended, so the position
    a note last matched at is still the right place to look. Enter copy mode,
    zero the offset, then scroll back far enough to put the line in the
    middle of the rows on screen - `goto-line` is avoided because what it
    means depends on an option.
    """
    raw = tm.fmt(claude, "#{history_size}\t#{pane_height}")
    history, height, _ = parse_view(raw)
    target = note.get("anchor_abs", note.get("abs_line"))
    if target is None:
        return 0
    # Mid-pane is not mid-screen once the window is taller than the
    # terminal: the viewport is pinned to the bottom, so centring in the
    # pane puts the text above everything you can see and the note leaves
    # the map it was clicked in. Centre in the rows on screen instead;
    # without a tall window the two are the same row.
    shown = min(height, client_area(tm, claude) or height)
    middle = height - shown // 2
    back = history - int(target) + middle
    back = max(0, min(back, history))
    if not back:
        return 0                      # already at the bottom: nothing hidden

    tm.ok("copy-mode", "-t", claude)
    tm.ok("send-keys", "-X", "-t", claude, "history-bottom")
    tm.ok("send-keys", "-X", "-N", str(back), "-t", claude, "scroll-up")
    rows = note.get("rows") or []
    if rows and rows[0] not in tm.capture(claude, 0, height - 1) and client:
        tm.ok("display-message", "-c", client,
              "sticky: that text is not in the pane's history any more")
    return 0


DISMISS_GRACE = 0.5         # how long a click stays "the one that closed it"


def dismissing(tm: Tmux, pane: str) -> bool:
    """True when this click is the one getting rid of a note prompt.

    Clicking away from a prompt finishes the note. It should not also press
    whatever was under the pointer - reaching for the nearest place to click
    is not the same as asking to strike a note out. So the first click is
    spent on the prompt and the second does what it says.

    Asked two ways because the answer arrives from two directions: the
    prompt may still be there, or `cmd_sweep` may have got to it first and
    left the time it did behind.
    """
    try:
        roles = tm.run("list-panes", "-t", pane, "-F",
                       "#{@sticky_role}").split()
    except RuntimeError:
        roles = []
    if "note" in roles:
        return True
    when = tm.run("show-options", "-gqv", "@sticky_dismissed").strip()
    try:
        return time.time() - float(when) < DISMISS_GRACE
    except ValueError:
        return False


def stand_down(tm: Tmux, pane: str, store) -> int:
    """The clock row clicked: off if it is on, on if it is off.

    The time itself is not thrown away, only moved aside, because a clock
    you have turned off is one you may well want back and the hour it was
    set for is not a thing anybody should have to remember. Nothing reads
    the value where it is parked except the row that draws it struck out.

    Off is off: the sidebar arms a tab by scanning it when it goes quiet,
    and would otherwise find the same notice a minute later and set the
    whole thing going again.
    """
    target = claude_pane(tm, pane) or pane
    # A double click arrives as two presses, and turning a thing off and
    # straight back on again is not what anybody meant by it.
    guard = os.path.join(store.dir, ".last-clock")
    try:
        with open(guard) as fh:
            if time.time() - float(fh.read()) < 1.0:
                return 0
    except (OSError, ValueError):
        pass
    try:
        with open(guard, "w") as fh:
            fh.write(str(time.time()))
    except OSError:
        pass

    armed = (tm.option(target, "@sticky_send_at") or "").strip()
    stood = (tm.option(target, "@sticky_send_at_off") or "").strip()
    if armed:
        tm.ok("set-option", "-p", "-t", target, "@sticky_send_at_off", armed)
        tm.ok("set-option", "-p", "-u", "-t", target, "@sticky_send_at")
        tm.ok("set-option", "-w", "-u", "-t", target, "@sticky_waiting")
    elif stood:
        tm.ok("set-option", "-p", "-t", target, "@sticky_send_at", stood)
        tm.ok("set-option", "-p", "-u", "-t", target, "@sticky_send_at_off")
        if stood.partition(":")[2].partition(":")[2]:
            # Only the kind that restarts an agent wears the clock on its
            # tab; a batch of notes on a timer never has.
            tm.ok("set-option", "-w", "-t", target, "@sticky_waiting", "1")
    else:
        return 0
    nudge(tm, pane)
    return 0


def cmd_click(args) -> int:
    """A click in the sidebar.

    Single click shows you where the note came from, double click edits it,
    and the [x] button at the right edge strikes it out. tmux sends a MouseUp
    for the second press of a double click as well, so a double click arrives
    as jump, edit, jump; the guard file drops that trailing jump.
    """
    tm = Tmux(args.socket)
    pane = args.pane
    if not pane:
        return 0
    if tm.fmt(pane, "#{pane_in_mode}") == "1":
        return 0                        # that was a selection, not a click
    if dismissing(tm, pane):
        return 0                        # that click was closing the prompt
    store = open_store(tm, pane, args.project,
                       getattr(args, 'store', None))
    data = store.load_hits()
    if data.get("pane") and data["pane"] != pane:
        return 0
    if args.id:
        hit = next((h for h in data.get("hits", []) if h["id"] == args.id),
                   {"id": args.id, "x": 10 ** 6, "onscreen": False})
    else:
        hit = next((h for h in data.get("hits", []) if h["row"] == args.y),
                   None)
    if hit is None:
        return 0
    if hit["id"] == CLOCK_HIT:
        return stand_down(tm, pane, store)
    notes = store.load()
    note = next((n for n in notes if n["id"] == hit["id"]), None)
    if note is None:
        return 0

    guard = os.path.join(store.dir, ".last-edit")
    if args.edit:
        try:
            with open(guard, "w") as fh:
                fh.write(str(time.time()))
        except OSError:
            pass
    elif args.x >= hit.get("x", 10 ** 6):
        note["deleted"] = not note.get("deleted")
        store.save(notes)
        nudge(tm, pane)
        return 0
    else:
        try:
            with open(guard) as fh:
                recent = time.time() - float(fh.read()) < 1.0
        except (OSError, ValueError):
            recent = False
        if recent:
            return 0                    # the tail of a double click
        if hit.get("onscreen") and not args.id:
            return 0                    # a click on something you can see
        return jump_to_note(tm, claude_pane(tm, pane) or pane, note,
                            args.client)

    command = [self_path(), "note", hit["id"], "--edit",
               "--project", store.project, "--store", store.dir]
    if args.socket:
        command += ["--socket", args.socket]
    claude = claude_pane(tm, pane) or pane
    if claude:
        command += ["--pane", claude]
    open_prompt(tm, command, claude)
    return 0


YEAR = 365 * 24 * 3600


def resume_command(record: dict, agent: Agent | None = None) -> str:
    """The command that reopens a remembered tab on its own conversation."""
    agent = agent or agent_named(record.get("agent"))
    command = record.get("command", agent.command)
    # Two ids, and only one of them is a conversation. `session` is the key
    # the notes are filed under - the id we chose, or a `tab-` name of ours
    # when the agent chose its own - and `agent_session` is what the agent
    # called the conversation, read back off the transcript it opened. They
    # are separate fields because the notes must keep the key they were
    # written under while only the agent's own id may go on a command line:
    # a tab started with a bare --continue has a key that no agent has ever
    # heard of.
    named = record.get("agent_session") or (
        "" if record.get("continued") else record.get("session", ""))
    if agent.can_resume and named:
        # The id is about to be appended, so any flag already naming one has
        # to go with its value - otherwise the command line says --resume
        # twice.
        naming = {agent.session_flag} if agent.session_flag else set()
        naming |= set(agent.resume_flags)
        # The agent's own half of the line: a sandboxed tab comes back
        # sandboxed, because what fences it is kept and only what it runs is
        # rewritten.
        fence, inside = split_command(command)
        words, out = inside.split(), []
        skip = False
        for word in words:
            if skip:
                skip = False
                continue
            if word in naming:
                skip = True
                continue
            if word in agent.bare_session_flags:
                continue                # the fork already happened
            out.append(word)
        return with_words(rejoin(fence, " ".join(out)),
                          [agent.resume_flags[0], named], agent)
    if agent.continue_flags and not names_a_session(command, agent):
        # No id to ask for: the agent named its own conversation and nothing
        # ever learned what it called it. Asking for the last conversation in
        # this directory is the closest there is, and it is what
        # `continue_flags` spells - without this a codex tab came back as a
        # bare `codex`, which is a new conversation wearing the old notes.
        return with_words(command, list(agent.continue_words), agent)
    # Either the line already says which conversation to open - the bare
    # --continue the tab was started with, kept exactly as it is - or this
    # agent has no way of being asked for one at all, and a flag it does not
    # have is never put on the line.
    return command


def open_tab(tm: Tmux, record: dict, command: str) -> str:
    """Put a remembered tab back on screen. Empty string if it would not start."""
    project = record.get("project") or os.getcwd()
    if not os.path.isdir(project):
        return ""
    virtual = int(record.get("virtual_rows") or 0)
    agent = agent_named(record.get("agent"))
    env = pane_env(agent)
    launch = prime_rows(command, virtual) if virtual else command
    make_home(command)                  # a tab put back is fenced as it was
    # Before the pane, so that a transcript the agent opens a moment later is
    # newer than this and one written yesterday is not.
    launched = time.time()
    config = write_config(self_path())
    name = record.get("name") or os.path.basename(project.rstrip("/"))
    # The room the agent will draw its replay into. A tab is opened
    # detached and draws before anybody looks at it, and what it draws at 80
    # columns stays wrapped at 80 for good - see `room_for_new_windows`.
    cols, rows = room_for_new_windows(tm)
    if not tm.server_running():
        left = tm.run("-f", config, "new-session", "-d", "-s", SESSION_NAME,
                      "-x", str(cols), "-y", str(rows),
                      "-n", name, "-c", project, *env,
                      "-P", "-F", "#{pane_id}", launch).strip()
    else:
        use_client_size(tm)
        left = tm.run("new-window", "-d", "-t", f"{SESSION_NAME}:", "-n", name,
                      "-c", project, *env, "-P", "-F", "#{pane_id}",
                      launch).strip()
    time.sleep(0.4)                     # a refused session dies about now
    if not tm.pane_exists(left):
        return ""
    install_hooks(tm)                   # this may be a server we just started
    width = int(record.get("width") or DEFAULT_SIDEBAR_WIDTH)
    tm.set_option(left, "@sticky_agent_cmd", command)
    mark_fenced(tm, left, command)
    tm.set_option(left, "@sticky_session", record.get("session", ""))
    tm.set_option(left, "@sticky_agent", agent.name)      # before the sidebar
    # On the window, not the pane: the status line resolves a format
    # against whichever pane is active, and half of a sticky window is
    # the sidebar.
    tm.ok("set-option", "-w", "-t", left, "@sticky_mark", agent.mark)
    count_rows(tm)      # the tab is an agent tab as of now
    mark_launch(tm, left, agent, launched, record.get("agent_session", ""))
    open_sidebar(tm, self_path(), left, project, width,
                 record.get("store") or None)
    if virtual:
        virtual_window(tm, tm.fmt(left, "#{session_name}:#{window_index}"),
                       virtual)
    record_window(record.get("session", ""), project=project,
                  index=tab_index(tm, left))
    return left


def reopen_tab(tm: Tmux, record: dict, client: str | None) -> tuple[str, str]:
    """Put one remembered tab back on its own conversation, and say how it went.

    The new pane, and what is worth telling whoever asked - empty when there
    is nothing to say. The conversation may be gone by now: deleted, expired,
    or an id the agent will not take, all of which look the same from here,
    which is a tab that dies the moment it starts. What comes back then is
    the same project and the same notes around a new conversation, and that
    is a difference the person who asked should hear about.

    Both `resume` and the `C-g o` picker come through here, so the two cannot
    drift apart on which line a record is reopened with.
    """
    agent = agent_named(record.get("agent"))
    command = follow_project(resume_command(record, agent),
                             record.get("project") or "")
    left = open_tab(tm, record, command)
    if left or not agent.can_resume:
        return left, ""
    # What comes off the line is the id as it appears *there*, which for a
    # discovered one is not the key the notes are filed under.
    asked = session_named(command, agent)
    fresh = " ".join(w for w in command.split()
                     if w not in agent.resume_flags
                     and (not asked or w != asked))
    left = open_tab(tm, record, fresh)
    return left, ("that conversation is gone, started a new one" if left
                  else "")


def ask(question: str, choices: str) -> str:
    """One keypress from the terminal, lower-cased. Empty if there is none."""
    if not sys.stdin.isatty():
        return ""
    sys.stdout.write(f"{question} [{choices}] ")
    sys.stdout.flush()
    try:
        answer = input().strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return "q"
    return answer[:1] if answer else choices[0]


def cmd_quit(args) -> int:
    """Close every window and stop the agents in them.

    Nothing is saved here that was not already saved: the records are written
    as tabs open and kept warm while they run. What quitting adds is which
    tabs were open at the end, so `resume --last` can offer that set rather
    than everything ever opened.
    """
    tm = Tmux(args.socket)
    if not tm.server_running():
        stop_gates()
        if not args.quiet:
            print("sticky: nothing running")
        return 0

    listing = tm.run("list-panes", "-a", "-F",
                     "#{@sticky_role}\t#{@sticky_session}\t"
                     "#{@sticky_project}\t#{@sticky_agent}")
    open_now = set()
    projects = []
    stopping = []
    for line in listing.splitlines():
        parts = [*line.split("\t"), "", "", "", ""][:4]
        if parts[0] == "claude" and parts[1]:
            open_now.add(parts[1])
            projects.append(os.path.basename(parts[2].rstrip("/")) or parts[2])
            # Named because you are about to end them: "stop Claude?" beside
            # a codex tab is a question about something that is not there.
            short = agent_named(parts[3]).short
            if short not in stopping:
                stopping.append(short)

    if not args.yes:
        listed = ", ".join(projects) if projects else "the session"
        ending = " and ".join(stopping) if stopping else "the agents"
        answer = ask(f"sticky: close {listed} and stop {ending}?", "n/y")
        if answer != "y":
            print("sticky: left alone")
            return 0

    # Remember the shape of this moment, so resume can offer it back whole.
    # Only the tabs that were up are stamped, and they are stamped as of
    # now, which is when they went. A record merely carrying an older
    # quit's mark has it cleared without being touched: moving its
    # `last_seen` would file a tab closed weeks ago under tonight's run,
    # which is the one thing `last_run` reads.
    for record in known_windows():
        session = record.get("session", "")
        if not session:
            continue
        was_open = session in open_now
        if was_open or record.get("open_at_quit"):
            record_window(session, touch=was_open, open_at_quit=was_open)

    tm.ok("kill-server")
    stop_gates()
    if not args.quiet:
        print(f"sticky: closed {len(open_now)} tab(s). "
              f"Bring them back with: sticky-chat resume")
    return 0


def run_summary(records: list[dict]) -> str:
    """The last run in one phrase: how many tabs, when, and which.

    Named rather than counted, because "9 tabs" is not something anybody
    can say yes to. Three names is what leaves room for the question on the
    same line; the rest are counted, and the picker lists them properly.
    """
    names = [tab_name(r) for r in records]
    shown = ", ".join(names[:3])
    if len(names) > 3:
        shown += f" and {len(names) - 3} more"
    when = ago(max(r.get("last_seen", 0) for r in records))
    was = "1 tab was" if len(names) == 1 else f"{len(names)} tabs were"
    return f"{was} open {when}: {shown}"


def not_showing(records: list[dict], tm: Tmux) -> list[dict]:
    """The remembered tabs that are not already on screen.

    Reopening a tab that is still running is a second tab on a live
    conversation, which the agent either refuses or - worse - takes. The
    panes are asked rather than the records, because a record's `last_seen`
    is kept warm by the very sidebar that would make it look closed.
    """
    here = tabs_showing(tm)
    return [r for r in records if r.get("session") not in here
            and r.get("store") not in here]


def conversation_of(record: dict) -> tuple[str, ...]:
    """Which conversation reopening this record lands on, as a key.

    Two records can share one, and that is what put the same conversation
    in two tabs after a resume. By id, when the line asks for one by name:
    a sidebar can read back the same id for two tabs started a moment apart
    in one project, since all it can ask is "the newest conversation here".
    And by project, when the line asks for the last conversation - every
    codex tab whose id was never read back comes back as `codex resume
    --last`, and two of those in one directory are the same conversation
    twice. Empty when the line opens a new one, which nothing can collide
    with.
    """
    agent = agent_named(record.get("agent"))
    command = resume_command(record, agent)
    named = session_named(command, agent)
    if named:
        return (agent.name, named)
    words = inner_command(command).split()
    if agent.continue_flags and any(w in agent.continue_flags for w in words):
        return (agent.name, os.path.realpath(record.get("project", "")),
                "last")
    return ()


def once_each(records: list[dict], tm: Tmux) -> tuple[list[dict], list[dict]]:
    """The records to reopen, and the ones left out as repeats.

    Newest first in, so the copy that was in use most recently is the one
    kept. A conversation already running in a pane counts as taken: the
    agent either refuses a second tab on it or - worse - lets both write.
    """
    taken = conversations_open(tm)
    keep, repeats = [], []
    for record in records:
        key = conversation_of(record)
        if key and key in taken:
            repeats.append(record)
            continue
        if key:
            taken.add(key)
        keep.append(record)
    return keep, repeats


def forget_window(session: str) -> None:
    try:
        os.unlink(os.path.join(windows_dir(), f"{session}.json"))
    except OSError:
        pass


def cmd_resume(args) -> int:
    """Reopen the tabs that were open when sticky last stopped.

    The last run, not the whole history. What you want back after a reboot
    is the desk you left, and every tab you have ever opened offered one at
    a time is a list you answer `q` to. The set goes back as a set, because
    that is how it went away - one question for all of it, `p` to go
    through it tab by tab instead.

    `--all` is the whole history, one at a time, for finding something
    older; `--yes` asks nothing, which is what a login item wants.
    """
    records = known_windows()
    if not records:
        print("sticky: no tabs remembered yet")
        return 0
    yes = bool(getattr(args, "yes", False))

    if args.all:
        stale = [r for r in records
                 if time.time() - r.get("last_seen", 0) > YEAR]
        if stale and not yes:
            answer = ask(f"sticky: {len(stale)} tab(s) untouched for a year. "
                         f"Forget them?", "n/y")
            if answer == "y":
                for record in stale:
                    forget_window(record.get("session", ""))
                records = [r for r in records if r not in stale]
        take_all = yes
    else:
        records = last_run(records)
        take_all = True                 # asked for as a set, just below

    tm = Tmux(args.socket)
    wanted, repeats = once_each(not_showing(records, tm), tm)
    if repeats:
        # Said, not silently dropped: the record is still there for
        # `resume --all`, and two tabs you remember having are now one.
        names = ", ".join(tab_name(r) for r in repeats)
        print(f"sticky: left out {names}: it would reopen a conversation "
              f"that is already open or coming back")
    if not wanted:
        print("sticky: those tabs are open already" if records
              else "sticky: nothing left to reopen")
        return 0

    if not args.all and not yes:
        answer = ask(f"sticky: {run_summary(wanted)}. Reopen them, "
                     f"or p to go through them one at a time?", "y/n/p")
        if answer == "p":
            take_all = False
        elif answer != "y":
            print("sticky: left closed")
            return 0

    if not take_all:
        # Said once, above the walk, rather than four letters at the end of
        # every row that you are left to guess at. `n` is the one that
        # skips; `q` stops the asking, and opens nothing more.
        print("sticky: y reopens it \u00b7 n skips it \u00b7 "
              "a reopens all the rest \u00b7 q stops here")

    opened = 0
    # In the order they sat, not the order they were last touched. `wanted`
    # comes newest-first, which is right for the list above and wrong for
    # the reopening: it is what had a session coming back shuffled.
    for record in in_tab_order(wanted):
        project = record.get("project", "?")
        if not take_all:
            seen = time.strftime("%d %b", time.localtime(
                record.get("last_seen", 0)))
            # Named as the summary above named it, not by its path: the
            # question is which of those tabs this is.
            answer = ask(f"  {tab_name(record)}  (last open {seen})",
                         "y/n/a/q")
            if answer == "q":
                break
            if answer == "a":
                take_all = True
            elif answer != "y":
                continue
        agent = agent_named(record.get("agent"))
        if not names_a_session(resume_command(record, agent), agent):
            # The line says nothing about which conversation to open, so
            # this tab comes back - same project, same notes - with a new
            # one in it. Said only when it is true: an agent that can be
            # asked for the last conversation here, or for one by the id
            # read off its transcript, is not starting fresh at all.
            print(f"sticky: {project}: {agent.label} cannot be asked for a "
                  f"conversation by name; the tab and its notes come back, "
                  f"the conversation starts fresh")
        left, said = reopen_tab(tm, record, args.client)
        if said:
            print(f"sticky: {project}: {said}")
        if left:
            opened += 1
        else:
            print(f"sticky: {project}: could not start", file=sys.stderr)

    if not opened:
        return 0
    if args.detach:
        return 0
    return attach(tm, None, args.client)


def reading_time(message: str) -> int:
    """Milliseconds a message stays on tmux's message line: four seconds
    at the least, longer by its length, half a minute at the most."""
    return max(4000, min(30000, 1500 + 70 * len(message)))


def said_log() -> str:
    return os.path.join(STATE_HOME, "messages.log")


def said(message: str) -> None:
    """Keep what was said, with the day and what was being run.

    tmux's message line holds one line for a second or two, and the next
    thing written there replaces it - its own `returned 1` included. What
    went wrong is then nowhere, so it is kept here as well: a file to read
    afterwards, and to show somebody else. Cut back when it has grown.
    """
    path = said_log()
    try:
        os.makedirs(STATE_HOME, exist_ok=True)
        if os.path.getsize(path) > 512 * 1024:
            with open(path, encoding="utf-8", errors="replace") as fh:
                kept = fh.readlines()[-500:]
            with open(path, "w", encoding="utf-8") as fh:
                fh.writelines(kept)
    except OSError:
        pass
    log_line(path, f"{time.strftime('%Y-%m-%d')} "
                   f"[{' '.join(sys.argv[1:3])}] {message}")


def tell(tm: Tmux, client: str | None, message: str) -> None:
    """Say something where it will be read.

    A command run from a key binding has no terminal of its own, and one run
    from a prompt pane has one that closes with it a moment later; tmux's
    message line outlives both. Without a client - `sticky-chat reopen` typed
    in a shell - the terminal that is there is the right place after all.
    """
    said(message)
    if client:
        # `#` doubled, because tmux reads a message as a format and what is
        # said here often has a path in it - sometimes one an agent chose.
        # Shown for as long as it takes to read: tmux's own time for a
        # message is under a second, which is enough for "copied" and not
        # for a sentence that says what to do next. A key still clears it.
        tm.ok("display-message", "-d", str(reading_time(message)),
              "-c", client, f"sticky: {message}".replace("#", "##"))
    else:
        print(f"sticky: {message}", file=sys.stderr)


def ago(when: float) -> str:
    """How long since a tab was last seen, in one short phrase.

    Coarse on purpose. The picker is answering "which of these was I in this
    morning", not "when exactly", and a column of timestamps would cost the
    room the rest of the row needs.
    """
    gap = time.time() - when
    if gap < 90:
        return "just now"
    if gap < 3600:
        return f"{int(gap // 60)}m ago"
    if gap < 86400:
        return f"{int(gap // 3600)}h ago"
    if gap < 30 * 86400:
        return f"{int(gap // 86400)}d ago"
    return time.strftime("%d %b", time.localtime(when))


def tab_name(record: dict) -> str:
    """What to call a remembered tab: its window name, or its project's."""
    return (record.get("name")
            or os.path.basename(record.get("project", "").rstrip("/"))
            or "?")


def comes_back(agent: Agent, command: str) -> str:
    """What reopening this tab brings back, for the picker's last column.

    Three answers, and `resume_command` has already chosen between them: a
    line naming an id reopens that very conversation, a line asking for one
    without naming it - `--continue`, `codex resume --last` - reopens the
    last conversation in that project, and a line saying nothing about
    conversations at all brings the tab and its notes back around a fresh
    one. Read off the command that is about to run rather than worked out
    again, so the row cannot promise what the line does not do.
    """
    if session_named(command, agent):
        return "same conversation"
    if names_a_session(command, agent):
        return "its last conversation"
    return "a new conversation"


def column(text: str, width: int) -> str:
    """`text` cut to `width` columns and padded out to them.

    Padded by what is drawn rather than by how many characters there are:
    the rows carry colour, and a project name is whatever the directory is
    called, which need not be one column per character.
    """
    text = truncate(text, width)
    return text + " " * max(0, width - visible(text))


def tab_row(number: int, record: dict) -> str:
    """One line of the picker: which tab, on what, how old, what comes back."""
    agent = agent_named(record.get("agent"))
    command = resume_command(record, agent)
    return (f"{number:>3}  {column(tab_name(record), 22)}  "
            f"{column(agent.name, 7)} {ago(record.get('last_seen', 0)):>8}  "
            f"{DIM}{comes_back(agent, command)}{RESET}")


def reopenable(tm: Tmux) -> list[dict]:
    """The remembered tabs worth offering, newest first.

    Two are left out. One already on screen, because reopening it would put
    a second tab on a conversation that is still running - asked of the panes
    rather than guessed from the record, which a live sidebar keeps warm. And
    one whose project directory has gone, because `open_tab` refuses those
    and a row that cannot be chosen is a row in the way.
    """
    here = tabs_showing(tm)
    out = []
    for record in known_windows():
        session = record.get("session", "")
        if not session or session in here or record.get("store") in here:
            continue
        if os.path.isdir(record.get("project", "")):
            out.append(record)
    return once_each(out, tm)[0]


def pick_tab(records: list[dict]) -> dict | None:
    """List the remembered tabs and read which one to open. None to cancel.

    Numbered newest first, because the tab you want back is nearly always
    the one that went away last - so Enter with nothing typed takes the first
    of them. A number that is not on the list is said so with what you typed
    still on the line to correct, exactly as a path that does not exist is at
    the new-tab prompt: the alternative is a prompt that closes having opened
    nothing, leaving you to work out which of the two happened.

    Only what fits in the pane is offered. Choosing by a number you cannot
    see is not choosing, and `resume` is still there for the whole list.
    """
    width, height = terminal_size()
    shown = records[:max(1, height - 4)]     # the title, the gap, the prompt
    print(f"{BOLD}Reopen a tab{RESET}  {DIM}Enter takes the first \u00b7 "
          f"a number picks \u00b7 Esc cancels{RESET}\n")
    for number, record in enumerate(shown, 1):
        print(truncate(tab_row(number, record), width))
    if len(shown) < len(records):
        print(f"{DIM}  \u2026 and {len(records) - len(shown)} older; "
              f"sticky-chat resume --all offers them all{RESET}")
    print()
    typed = ""
    while True:
        outcome, typed = prompt_line("tab> ", typed)
        if outcome != "save":
            return None                 # Esc, or the pane closed: open nothing
        text = typed.strip()
        if not text:
            return shown[0]
        if text.isdigit() and 1 <= int(text) <= len(shown):
            return shown[int(text) - 1]
        print(f"{DIM}no tab numbered {text}{RESET}\n")


def open_reopen_prompt(tm: Tmux, binary: str, args) -> int:
    """Put the picker on screen as a floating pane, carrying its context.

    The same shape as the new-tab prompt and for the same reason: the key
    binding arrives through run-shell, which is the thing that expands the
    `#{}` in what it runs, so by the time we are here the socket, the client
    and the pane are real strings that can simply be handed over. Naming a
    popup in the config instead hands sticky those braces as text - and a
    popup would swallow the click that closes it besides.
    """
    command = [binary, "reopen"]
    if args.socket:
        command += ["--socket", args.socket]
    if getattr(args, "client", None):
        command += ["--client", args.client]
    try:
        open_prompt(tm, command, getattr(args, "source_pane", None), "40%")
    except RuntimeError as exc:
        tell(tm, getattr(args, "client", None),
             f"could not open the reopen prompt: {exc}")
        return 0                        # see open_project_prompt
    return 0


def cmd_reopen(args) -> int:
    """Pick one remembered tab and put it back, without leaving the session.

    `resume` is these same records asked about one at a time, in a terminal,
    at the start of a session. This is the one you want now: `C-g o` opens
    the picker in the same floating pane the new-tab key uses, and opening
    is `resume`'s own path, so a tab comes back here exactly as it would
    there.
    """
    tm = Tmux(args.socket)
    records = reopenable(tm)
    if not records:
        # Asked before the pane rather than inside it, so the key does not
        # flash an empty prompt open to say there was nothing to pick.
        tell(tm, args.client,
             "nothing to reopen: no remembered tab that is not already open")
        return 0
    if args.ask:
        return open_reopen_prompt(tm, self_path(), args)

    record = pick_tab(records)
    if record is None:
        return 0                        # cancelled: nothing was opened
    left, said = reopen_tab(tm, record, args.client)
    if not left:
        tell(tm, args.client, f"{tab_name(record)}: could not start")
        return 1
    if said:
        tell(tm, args.client, f"{tab_name(record)}: {said}")
    if args.detach:
        print(left)
        return 0
    return attach(tm, tm.fmt(left, "#{session_name}:#{window_index}"),
                  args.client)


# What a quote can be before it is not worth searching for, and how many
# of them one search will carry.
#
# The search runs inside the tmux server, which does one thing at a time,
# and it runs over the whole scrollback: while it is going, every pane and
# every keystroke waits for it. Measured against an 1867-row history, forty
# whole rows of quote came to a 6599-character expression and blocked the
# server for 1690ms - on every entry into copy mode, which is every turn of
# the wheel. Eight quotes of forty characters is a tenth of that pattern and
# a tenth of the wait, and what it costs is the ninth-oldest note on screen
# not lighting up. The first line of a quote is distinctive long before its
# fortieth character.
MARK_QUOTES = 8

# The most alternative-times-lines of searching a scroll may cost, which is
# how the number of quotes is decided on a pane with a long history: eight
# quotes over two hundred thousand rows is seconds of a frozen server, and
# one quote over the same rows is a fifth of that. A tab with little history
# still gets all eight.
MARK_BUDGET = 120_000


MARK_CHARS = 40


def mark_pattern(notes: list[dict], within: str = "",
                 limit: int = MARK_QUOTES) -> str:
    """One regular expression matching every line that has a note on it.

    tmux's copy-mode search takes an extended regular expression and paints
    every match with `copy-mode-match-style`, so the whole set goes in as
    one alternation. What is matched is the row as it was captured rather
    than the quote as it was stored: the quote is what you selected, which
    may be half a line, and a half-line highlight reads as a mistake.

    Only the notes still open, newest first, and only the ones whose text is
    on `within` - the lines you can see. Everything else is in the sidebar's
    band, which is where a list of notes belongs.

    The number of alternatives is the price. tmux scans the *whole* history
    for a search and marks every match in it, which on a pane holding two
    hundred thousand lines takes seconds inside the server - and the server
    is where every other pane is drawn from. Measured at sixty thousand
    lines: a quarter of a second for one alternative, nearly a second for
    eight, four when the machine is busy. So a quote that is not in front of
    you is never searched for, which in the ordinary case means no search at
    all - and a pattern matching nothing is the most expensive search there
    is.
    """
    def newest(note: dict) -> float:
        # Through `unix_time`, which never raises and takes a number or an
        # ISO-8601 string either way. A store writes `created` as
        # `2026-10-06T00:00:24` and a `float()` of that put a traceback in
        # the pane on every single scroll - the one shape the tests had not
        # used, because they wrote the field as a number.
        return -unix_time(note.get("created"))

    seen, out = set(), []
    for note in sorted(notes, key=newest):
        if note.get("deleted") or note.get("status") == "committed":
            # The ones still open. A note already sent is a note you have
            # dealt with, and lighting it costs the same as lighting one you
            # have not.
            continue
        rows = note.get("rows") or [note.get("quote", "")]
        line = (rows[0] or "").strip()[:MARK_CHARS]
        if len(line) < 3 or line in seen:
            # Two words are matched all over a pane and light up rows that
            # nobody annotated, which is worse than lighting up none.
            continue
        if within and line not in within:
            continue                    # nothing it could light is on screen
        seen.add(line)
        out.append(re.sub(r"([.\[\]()*+?{}|^$\\])", r"\\\1", line))
        if len(out) >= max(1, limit):
            break
    return "|".join(out)


def cmd_marks(args) -> int:
    """Light up the lines that have notes, in the pane you scrolled back in.

    tmux will not restyle a pane that is being written to, but a pane you
    have scrolled back in is in copy mode, and copy mode paints its search
    matches. So the search is set for you on the way in: reading back is
    exactly when knowing which lines you have already marked is worth
    something, and it costs a keystroke you were pressing anyway.
    """
    tm = Tmux(args.socket)
    pane = args.pane
    if not pane:
        return 0
    # Three questions in one invocation: is this pane reading back at all,
    # is a selection being made in it, and where the view and the cursor
    # are - because everything below has to put those two back.
    try:
        state = tm.fmt(pane, "#{pane_in_mode}\t#{selection_present}"
                             "\t#{scroll_position}\t#{copy_cursor_y}"
                             "\t#{history_size}\t#{pane_height}")
    except RuntimeError:
        return 0
    mode, _, rest = state.partition("\t")
    selecting, _, rest = rest.partition("\t")
    scrolled, _, rest = rest.partition("\t")
    cursor, _, deep = rest.partition("\t")
    deep, _, tall = deep.partition("\t")
    if mode.strip() != "1":
        return 0                        # not reading back: nothing to paint
    if selecting.strip() == "1":
        # A selection is being made right now. A search moves the cursor,
        # and a moving cursor with an anchor down takes everything between
        # the two with it: you reach for three words and get the afternoon.
        return 0
    if tm.run("show-options", "-gqv", "@sticky_marks").strip().lower() in (
            "off", "0", "no", "false"):
        return 0
    project = resolve_project(tm, pane, args.project)
    store = open_store(tm, pane, project, getattr(args, "store", None))
    # The rows a mark could possibly land on, in one capture, before tmux is
    # asked to search for anything. This is the whole of the fix for a
    # scroll that froze the session: a search costs the entire history and
    # marks every match in it, so the question worth answering first is
    # whether there is anything to find - and for notes taken further back
    # than you are reading, there is not.
    rows = int(deep) if deep.strip().isdigit() else 0
    if rows > MARK_BUDGET:
        # Further than the lighting is worth. One alternative over two
        # hundred thousand rows is still most of a second with the server
        # blocked, and the server is where every other pane is drawn from -
        # so a tab that has printed that much goes unlit, and its notes are
        # in the sidebar where the list of them belongs.
        return 0
    # The lines you are looking at, and nothing else. One capture of one
    # screen, taken where the scroll has you rather than where the pane is
    # live: reading back ten thousand rows, what is worth lighting is the
    # ten thousandth, not the last. A quote that is not in here is not
    # searched for, which is what stops a scroll freezing the session.
    try:
        back = int(scrolled) if scrolled.strip().isdigit() else 0
        high = int(tall) - 1 if tall.strip().isdigit() else 0
        near = "\n".join(tm.capture(pane, -back, high - back, joined=True))
    except RuntimeError:
        near = ""
    # And how many to ask for, which is the price of the search: a pane with
    # a short history can afford all of them, one with a long one cannot.
    pattern = mark_pattern(store.load(), near,
                           MARK_BUDGET // rows if rows > MARK_BUDGET // MARK_QUOTES
                           else MARK_QUOTES)
    if not pattern:
        return 0

    def number(text: str, fallback: int = 0) -> int:
        text = text.strip()
        return int(text) if text.lstrip("-").isdigit() else fallback

    # A search jumps to a match, and being yanked somewhere else is not what
    # scrolling back means. Both halves of where you were have to go back:
    # the view, and the cursor inside it. Putting only the view back leaves
    # the cursor wherever the match was, which is the next selection you
    # make starting somewhere you have never been.
    was, sat = number(scrolled), number(cursor)
    tm.ok("send-keys", "-t", pane, "-X", "search-backward", pattern)
    after = tm.fmt(pane, "#{scroll_position}\t#{copy_cursor_y}")
    now, _, seat = after.partition("\t")
    now, seat = number(now, was), number(seat, sat)
    if now != was:
        tm.ok("send-keys", "-t", pane, "-X", "-N", str(abs(was - now)),
              "scroll-up" if was > now else "scroll-down")
    if seat != sat:
        tm.ok("send-keys", "-t", pane, "-X", "-N", str(abs(sat - seat)),
              "cursor-up" if sat < seat else "cursor-down")
    if not getattr(args, "quiet", False):
        print("sticky: the annotated lines are lit while you read back")
    return 0


def cmd_trace(args) -> int:
    """Put one line in the sidebar log, from a key binding or a hook.

    A timeline is only worth anything if everything that happened is on the
    same one: the click, the hooks it set off, what `fit` did, and every
    sidebar that woke up because of it. The bindings that call this are
    guarded on the log being on, so nothing is started while it is off.
    """
    tm = Tmux(args.socket)
    path = tm.run("show-options", "-gqv", "@sticky_log").strip()
    if path:
        log_line(path, f"-- {args.label}")
    return 0


def cmd_log(args) -> int:
    """Turn the sidebar's log on or off, or say where it is going.

    A tab that marks itself unread when nothing happened is a thing you can
    only catch in the act: the answer is always "what changed on screen",
    and the screen has moved on by the time anybody asks. So the sidebars
    keep a diff of every change they act on, and the switch is a global
    option they read out of the query they were making anyway - which is
    why this takes effect at once and does not want a reload.
    """
    tm = Tmux(args.socket)
    if not tm.server_running():
        die("no sticky session; run: sticky-chat start")
    if args.off:
        tm.ok("set-option", "-gu", "@sticky_log")
        print("sticky: log off")
        return 0
    if not args.path:
        where = tm.run("show-options", "-gqv", "@sticky_log").strip()
        print(f"sticky: log going to {where}" if where else "sticky: log off")
        return 0
    path = os.path.abspath(os.path.expanduser(args.path))
    directory = os.path.dirname(path) or "."
    if not os.path.isdir(directory):
        die(f"not a directory: {directory}")
    tm.ok("set-option", "-g", "@sticky_log", path)
    print(f"sticky: log going to {path}")
    return 0


def cmd_reload(args) -> int:
    """Re-apply everything sticky owns to a session that is already running.

    The generated config is rewritten and sourced, and every sidebar is
    closed and reopened so it comes back running the current code. The Claude
    panes are left alone, so this is safe to run mid-conversation - it is the
    loop to use while working on sticky itself.
    """
    tm = Tmux(args.socket)
    # One at a time. A reload of a dozen tabs on a busy machine took minutes,
    # so the key got pressed again - and two reloads each read the same list
    # of sidebars, each killed the same old one and each opened a new one,
    # which left every tab with two or three. Per server, and beside the
    # rest of sticky's state rather than in $TMPDIR: a key binding runs with
    # the tmux server's environment and a shell with its own, and the two
    # need not agree on where temporary files go. The lock itself goes with
    # the process holding it, so a reload that died leaves nothing to clear.
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", tm.socket)
    lock_path = os.path.join(private_dir(os.path.dirname(windows_dir())),
                             f"reload-{name}.lock")
    lock = open(lock_path, "w")  # noqa: SIM115 - held to the end, on purpose
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        said = "sticky: a reload is already running; it restarts every sidebar"
        if args.quiet:
            # From the key, where printing would open the pane's output view.
            tm.ok("display-message", said)
        else:
            print(said)
        return 0
    try:
        return reload_locked(tm, args)
    finally:
        lock.close()


def reload_locked(tm: Tmux, args) -> int:
    config = write_config(self_path())
    if not tm.server_running():
        if not args.quiet:
            print(f"sticky: wrote {config} (no server running)")
        return 0
    tm.run("source-file", config)
    install_hooks(tm)

    fields = ("#{pane_id}\t#{@sticky_role}\t#{@sticky_partner}\t"
              "#{@sticky_project}\t#{@sticky_width}\t#{@sticky_store}")
    rows = [(line.split("\t") + [""] * 6)[:6]
            for line in tm.run("list-panes", "-a", "-F", fields).splitlines()
            if line.strip()]
    # Every sidebar a tab has, not one of them: a tab that somehow came by
    # two - two reloads at once did it - is put right by the next reload
    # instead of keeping the spare for good.
    sidebars: dict[str, list[list[str]]] = {}
    for row in rows:
        if row[1] == "sidebar":
            sidebars.setdefault(row[2], []).append(row)

    restarted = 0
    for row in rows:
        pane, role, _partner, project, width, store = row
        if role != "claude":
            continue
        for old in sidebars.get(pane, []):
            width = width or old[4]
            store = store or old[5]
            project = project or old[3]
            tm.ok("kill-pane", "-t", old[0])
        open_sidebar(tm, self_path(), pane,
                     project or resolve_project(tm, pane, None),
                     int(width or DEFAULT_SIDEBAR_WIDTH), store or None)
        restarted += 1

    if not args.quiet:
        print(f"sticky: reloaded {config}, restarted {restarted} sidebar(s)")
    return 0


def cmd_restore(args) -> int:
    """Put the sidebar back after it was closed."""
    tm = Tmux(args.socket)
    if not tm.server_running():
        die("no sticky session; run: sticky-chat start")
    target = args.pane or f"{SESSION_NAME}:"
    listing = tm.run("list-panes", "-t", target, "-F",
                     "#{pane_id}\t#{@sticky_role}\t#{@sticky_project}")
    panes = [line.split("\t") for line in listing.splitlines() if line.strip()]
    for row in panes:
        if len(row) > 1 and row[1] == "sidebar":
            if not args.quiet:
                print(f"sticky: the sidebar is already open ({row[0]})")
            return 0
    left = next((row[0] for row in panes if len(row) > 1 and row[1] == "claude"),
                panes[0][0] if panes else None)
    if not left:
        die("no pane to attach a sidebar to")
    project = resolve_project(tm, left, args.project)
    width = tm.option(left, "@sticky_width") or str(args.sidebar_width)
    right = open_sidebar(tm, self_path(), left, project, int(width),
                         tm.option(left, "@sticky_store") or None)
    if not args.quiet:
        print(right)
    return 0


def ask_agent(here: str) -> str:
    """Which agent, on one line. Empty if it was cancelled.

    Its own function because two callers ask it: the new-tab prompt, which
    asks all three questions, and `sticky-chat start`, which asks the ones
    the command line did not answer. It opens on the agent in the tab the key
    was pressed in - beside a Gemini tab the answer is almost always Gemini
    again - and Enter takes it, so the common case is the keystrokes it
    always was.

    Only what is installed is offered, because a tab in an agent this machine
    does not have is a tab that exits as it opens. `here` is listed whether
    it is installed or not: it is what the answer will be if Enter is
    pressed, and a list that does not contain the answer on the line reads as
    a bug.
    """
    offered = [agent.name for agent in installed_agents()]
    if here not in offered:
        offered.insert(0, here)

    def complete_agent(word: str) -> tuple[str, list[str]]:
        stem = "".join(word.split("(", 1)[0].split()).lower()
        fits = [name for name in offered if name.startswith(stem)]
        if not fits:
            return word, []
        return os.path.commonprefix(fits), fits

    # Whose each one is, in brackets: said, never to be typed.
    listed = " \u00b7 ".join(
        f"{name} ({AGENTS[name].maker})"
        if name in AGENTS and AGENTS[name].maker else name
        for name in offered)
    print(f"\n{DIM}{listed}{RESET}")
    want = here
    while True:
        outcome, typed = prompt_line("agent>   ", want,
                                     complete=complete_agent)
        if outcome != "save":
            return ""
        want = typed.strip() or here
        name = known_name(want)
        if name:
            return name
        print(f"{DIM}no such agent: {want}{RESET}\n")


def said_line(label: str, value: str) -> None:
    """A decision already made, printed where it would have been asked.

    `sticky-chat start --agent codex` has answered the second question, and
    the block reads as the same three lines whether an answer was typed here
    or on the command line - which is what makes it obvious that the one you
    did not pass is the one being asked about.
    """
    print(f"{DIM}{label}{value}{RESET}")


def ask_project(tm: Tmux, source: str | None, given: str | None,
                ask_where: bool = True, agent: str = "",
                fence: str = "") -> tuple[str, str, str]:
    """Ask what a new tab is for, what runs in it, and what fences it.

    Each of the three can arrive already answered, and then it is printed
    rather than asked: `given` with `ask_where=False` is the directory off
    the command line, `agent` is `--agent`, `fence` is `--sandbox`. That is
    what lets `sticky-chat start ~/thing` ask the two questions it used to
    answer for you without asking again about the path you just typed.

    tmux's own command-prompt cannot complete a filename, so a path with one
    letter wrong came back as a failed run-shell somewhere off screen, and no
    tab. A prompt of our own can: it has a real terminal, so Tab works, and a
    path that does not exist is said so on the spot, with what you typed
    still on the line to correct.

    The second line is which agent, because a tab is two decisions and only
    one of them was ever asked - `ask_agent` is the line itself, and `shell`
    being in its list is what retired the separate key for a shell tab.

    The third line is how much of your disk that agent can reach, and it is
    here rather than in a flag because it is a per-tab decision: a container
    for the repository you are letting an agent loose in, nothing for the
    one you are reading through together. It opens on the answer you gave
    last time, or - until you have given one - on the fence in the tab you
    pressed the key in, and what you pick is written down as the next tab's
    default.

    An empty project means it was cancelled.
    """
    start = given or ""
    if not start and source:
        try:
            start = tm.fmt(source, "#{pane_current_path}")
        except RuntimeError:
            start = ""
    print(f"{BOLD}New tab{RESET}  {DIM}Tab completes \u00b7 Enter opens "
          f"\u00b7 Esc cancels{RESET}\n")
    # Started here and asked about below: finding out whether this machine
    # can run a container is a round trip to a daemon, and a prompt that
    # stops for it loses what you typed into the stop. By the time the third
    # question is reached the answer is in. Only when there is a third
    # question - an answer that came with `--sandbox` needs nothing warmed.
    if not fence:
        warm_up()
    text = start or os.getcwd()
    path = os.path.abspath(os.path.expanduser(text))
    # A directory that was named and is not there is asked about after all,
    # because a line with the path still on it is the cheapest way to fix a
    # typo - better than dying and making somebody retype the command.
    if not ask_where and os.path.isdir(path):
        said_line("project> ", path)
    else:
        while True:
            outcome, typed = prompt_line("project> ", text,
                                         complete=complete_path)
            if outcome != "save":
                return "", "", ""
            text = typed.strip()
            if not text:
                return "", "", ""
            path = os.path.abspath(os.path.expanduser(text))
            if os.path.isdir(path):
                break
            print(f"{DIM}no such directory: {path}{RESET}\n")

    here = agent_of(tm, source).name if source else DEFAULT_AGENT
    if agent:
        name = agent
        said_line("\nagent>   ", name)
    else:
        name = ask_agent(here)
        if not name:
            return "", "", ""

    # What the agent may reach. The answer you gave last time wins, because
    # it is an answer rather than an inference - and unlike the agent line,
    # which follows the tab it was pressed in, this one is a standing
    # preference about your own machine. Until there is one, the fence on
    # the tab this was opened from, and failing that the strongest fence
    # this machine can run.
    if fence:
        said_line("sandbox> ", fence)
        return path, name, fence
    if name == SHELL.name:
        # Not asked of a shell. It is your own terminal, there to look at
        # what an agent did from outside the fence, and the shell it runs is
        # the host's, which no image has. `--sandbox` still says otherwise.
        return path, name, OFF.name
    was = fenced_by(launched_as(tm, claude_pane(tm, source) or source,
                                agent_named(name))) if source else ""
    fence = remembered() or was or suggested_fence()
    fences = {choice.name: unavailable(choice) for choice in FENCES}
    # Only the ones that can be had, each saying what the agent could reach
    # from inside it - the question being asked. A fence this machine cannot
    # run is left out rather than listed with its excuse: a row you cannot
    # choose is a row to read past, and on a Mac that made the list longer
    # than the choice. Typing its name still answers why, which is where
    # that belongs. Aligned rather than run together, because options read at
    # the moment of answering are a thing to compare, not prose, and wrapped
    # to the pane because the prompt is a floating pane two thirds of a
    # window wide rather than a terminal.
    print()
    room = max(32, terminal_width() - 2)
    for choice in FENCES:
        if fences[choice.name]:
            continue
        rows = wrap(choice.blurb, room - 11, 3) or [choice.blurb]
        print(f"{DIM}  {choice.name:<8} {rows[0]}{RESET}")
        for more in rows[1:]:
            print(f"{DIM}  {'':<8} {more}{RESET}")
    # The same lines whatever this machine can run, because they are about
    # what a fence is rather than about the machine - and the one people are
    # caught by is the middle one: "nothing else of yours" includes the share
    # you had mounted.
    for note in fence_notes():
        for n, line in enumerate(wrap(note, room - 4, 3)):
            print(f"{DIM}  {' ' if n else chr(0x2022)} {line}{RESET}")

    def complete_fence(word: str) -> tuple[str, list[str]]:
        # Completes what is listed. A fence that cannot be had is still
        # accepted if you type it out, and answered with the reason.
        fits = [f.name for f in FENCES if f.name.startswith(word.lower())
                and not fences[f.name]]
        if not fits:
            return word, []
        return os.path.commonprefix(fits), fits

    offered = fence
    while True:
        outcome, typed = prompt_line("sandbox> ", fence,
                                     complete=complete_fence)
        if outcome != "save":
            return "", "", ""
        # An empty line is the line as it was offered, the way the agent
        # question above reads one - and not an inference of its own, because
        # the answer that costs minutes is not one to arrive at by default.
        fence = typed.strip() or offered
        chosen = fence_named(fence)
        if not chosen:
            print(f"{DIM}no such sandbox: {fence}{RESET}\n")
            continue
        why = fences[chosen.name]
        if why:
            # Said here, where there is a line to correct it on. Said later
            # it is a tab that did not open and a message in a pane that is
            # already closing.
            print(f"{DIM}{chosen.name}: {why}{RESET}\n")
            continue
        remember(chosen.name)
        return path, name, chosen.name


def open_project_prompt(tm: Tmux, binary: str, args) -> int:
    """Open the prompt for a new tab's project, carrying its flags along.

    The key binding arrives through run-shell, which has no terminal of its
    own, so the asking needs a pane. It is opened from here rather than named
    in the config because only run-shell expands the `#{}` in what it runs -
    by the time we are here the socket, the client and the pane are real
    strings, and can simply be handed over.
    """
    command = [binary, "new", "--ask-here"]
    if args.socket:
        command += ["--socket", args.socket]
    if getattr(args, "client", None):
        command += ["--client", args.client]
    if getattr(args, "source_pane", None):
        command += ["--from", args.source_pane]
    if args.virtual_rows:
        command += ["--virtual-rows", str(args.virtual_rows)]
    if args.sidebar_width != DEFAULT_SIDEBAR_WIDTH:
        command += ["--sidebar-width", str(args.sidebar_width)]
    if getattr(args, "local", False):
        command.append("--local")
    if getattr(args, "menus", False):
        command.append("--menus")
    if getattr(args, "agent", None):
        command += ["--agent", args.agent]
    if getattr(args, "agent_cmd", None):
        command += ["--agent-cmd", args.agent_cmd]
    if getattr(args, "sandbox", None):
        command += ["--sandbox", args.sandbox]
    if getattr(args, "sandbox_image", None):
        command += ["--sandbox-image", args.sandbox_image]
    for word in getattr(args, "sandbox_arg", None) or []:
        command += ["--sandbox-arg", word]
    for word in getattr(args, "allow_read", None) or []:
        command += ["--allow-read", word]
    for word in getattr(args, "allow_write", None) or []:
        command += ["--allow-write", word]
    if args.dir:
        command.append(args.dir)

    try:
        open_prompt(tm, command, getattr(args, "source_pane", None), "40%")
    except RuntimeError as exc:
        # 0 although it failed: run-shell answers a 1 with its own
        # `returned 1`, written over the message that says why.
        tm.ok("display-message",
              f"sticky: could not open the project prompt: {exc}")
        return 0
    return 0


def cmd_sweep(args) -> int:
    """Close the panes that have nothing left to do.

    Two of them. A sidebar whose Claude has ended, because a tab is the two
    panes together - run from `pane-exited`, and asked the other way round,
    of the sidebars, because the pane that died cannot be asked anything by
    then and `#{pane_id}` in a hook is whatever happens to be active rather
    than what went. And a note prompt you have clicked away from - run from
    `window-pane-changed`, which is the event a popup could never give us.
    """
    tm = Tmux(args.socket)
    if not tm.server_running():
        return 0
    rows = [line.split("\t") for line in tm.run(
        "list-panes", "-a", "-F",
        "#{pane_id}\t#{@sticky_role}\t#{@sticky_partner}\t"
        "#{?pane_active,1,0}").splitlines()
        if line.strip()]
    alive = {row[0] for row in rows}
    closed = 0
    for row in rows:
        pane, role, partner, active = [*row, "", "", ""][:4]
        orphaned = role == "sidebar" and partner and partner not in alive
        # A prompt you have clicked away from is a prompt you are done with.
        # Closing it sends SIGHUP to what is running there, which is what
        # saves the note: this is the whole of "click outside to finish".
        finished = role == "note" and active != "1"
        if orphaned or finished:
            tm.ok("kill-pane", "-t", pane)
            closed += 1
        if finished:
            # The click that dismissed it is on its way to `cmd_click` as
            # well. One click should do one thing, so leave a mark it can
            # see - the server is the only thing both processes share, and
            # they are racing, so the pane being gone is not enough.
            tm.ok("set-option", "-g", "@sticky_dismissed", str(time.time()))
    if not getattr(args, "quiet", False):
        print(f"sticky: closed {closed} pane(s) with nothing left to do")
    return 0


def fence_tab(command: str, project: str, agent: Agent, args,
              inherited: bool = False) -> str:
    """The command a tab really runs: `command`, with a fence around it.

    Which fence is three answers in order of how explicit they are. `--sandbox`
    said it, and that is the end of it - including `--sandbox off`, which is
    how you get a tab on the host beside a tab in a container. A tab opened
    beside another one keeps what that one had, because "another tab like
    this" means like this one; so does a command line you named yourself,
    which is the one case where we have no idea what the words mean. With
    none of those, the answer given last time - and on a machine that has
    never been asked, a container if this machine can run one.

    A fence that was asked for and cannot be had stops the tab. A fence
    nobody asked for and cannot be had steps aside and says so: the default
    is a preference, and a preference should not be able to make
    `sticky-chat start` fail on a laptop where docker happens to be down.

    "Cannot be had" includes a fence that would open on a command that is
    not in it. The namespace fence replaces your home, and an agent
    installed under your home is then not there: the pane's command would
    fail, and a pane whose command fails is a window and a sidebar gone
    before you have read why. Asked here instead, where there is still a
    tab to keep.
    """
    asked = (getattr(args, "sandbox", "") or "").strip()
    if asked:
        fence = fence_named(asked)
        if not fence:
            # Said here because the name that gets typed is usually not a
            # typo: `--sandbox` is a flag two of the agents have of their
            # own, and sticky's parser takes it first. Flags sticky does not
            # know already go to the agent; the ones it does know need `--`
            # to get there, and that is the whole of the fix.
            die(f"no such sandbox: {asked} (one of {fence_choices()})"
                f"\n  --sandbox is sticky's own fence. If you meant the "
                f"agent's flag of that name, put it after `--`, where "
                f"everything\n  reaches the agent untouched:\n"
                f"    sticky-chat start . -- --sandbox {asked}")
    elif inherited or getattr(args, "agent_cmd", None) or agent is SHELL:
        return command
    else:
        fence = fence_named(default_fence())
    if not fence or not fence.needs:
        return refence(command, fence, project, agent) if fence else command
    # Written down before the line is composed, because composing is what
    # reads them: `--allow-read` is `sticky-chat grant` said at the door, and
    # the next tab on this project has it without being told again.
    for write, paths in ((False, getattr(args, "allow_read", None)),
                         (True, getattr(args, "allow_write", None))):
        for path in paths or []:
            problem = grant(project, path, write)
            if problem:
                die(f"--allow-{'write' if write else 'read'} {path}: "
                    f"{problem}")
    why = unavailable(fence)
    extra = list(getattr(args, "sandbox_arg", None) or [])
    if not why:
        why = unreachable(fence, command, project, extra)
    if why and not asked:
        print(f"sticky: no {fence.name} sandbox for this tab: {why}",
              file=sys.stderr)
        return refence(command, fence_named("off"), project, agent)
    if why:
        die(f"--sandbox {fence.name}: {why}")
    if not fence.tested:
        # The same notice an unproven agent profile gets, for the same
        # reason and in the same place: the tab that is about to run it is
        # where somebody is looking.
        print(f"sticky: the {fence.name} sandbox is not proven yet - "
              f"{fence.caveat}.", file=sys.stderr)
    image = (getattr(args, "sandbox_image", "") or image_for(project))
    # Nobody asked for this fence on this command line - it is the answer on
    # record - and the first tab of an engine has an image to build before it
    # can open: a base image pulled and a few minutes of building, which is
    # the last thing `sticky-chat start` should do without a word. So it is
    # asked, here, where saying no costs nothing. Enter means yes: the fence
    # is the answer on record, so building what it needs is what was asked
    # for, and `n` is the one that has to be typed. With no terminal to ask
    # at nothing is built - a script does not get minutes it never saw. An
    # explicit
    # `--sandbox` is not asked at all - naming a container is asking for the
    # image it runs - and neither is a tab whose image is already built.
    unbuilt = fence.uses_image and not image_built(image, fence.cli)
    if unbuilt and not asked and ask(
            f"sticky: {fence.name} has no {image} yet. Build it "
            f"now? (a few minutes, and a base image to "
            f"download)", "y/n") != "y":
        print(f"sticky: no {image} for {fence.name} yet, so this tab is not "
              f"fenced - `{build_hint(image, fence.name)}` builds "
              f"one", file=sys.stderr)
        return refence(command, fence_named("off"), project, agent)
    if unbuilt:
        # Only a fence that runs one. There is nothing to build for a
        # namespace, and a first tab that went away for three minutes to
        # build an image it would never run would be hard to forgive.
        if image != DEFAULT_IMAGE and not (
                is_project_image(image)
                and os.path.exists(dockerfile_path(image))):
            # Somebody else's image: building it from our Dockerfile would
            # produce something that is not what they named, under their
            # name.
            die(f"no such image: {image}")
        problem = build_when_ready(
            fence, image,
            saying=f"sticky: building {image} for {fence.cli} - this "
                   f"happens once per engine, and takes a while")
        if isinstance(problem, NotBuilt) and not asked:
            # An n on the way to the build is an n to the build: it was
            # said that nothing is built then, and the tab opens all the
            # same. A build that ran and failed is another matter.
            print(f"sticky: {problem}, so this tab is not fenced",
                  file=sys.stderr)
            return refence(command, fence_named("off"), project, agent)
        if problem:
            die(problem)
    if fence.uses_image and net_on() and not runs_in_image(
            image, "python3", cli=fence.cli):
        # The forwarder that stands in for a network is a Python
        # script, and without it a tab with no network has no agent.
        die(f"the network of a container tab is fenced, and {image} "
            f"has no python3 for the forwarder that takes its place: "
            f"`sticky-chat sandbox --build {fence.name}` rebuilds it "
            f"(delete ~/.sticky/sandbox/Dockerfile first if it is an "
            f"old one), or `sticky-chat sandbox --net off` leaves the "
            f"network open")
    return refence(command, fence, project, agent, image, extra)


def mark_fenced(tm: Tmux, pane: str, command: str) -> None:
    """Write down on a tab whether its agent is fenced: the home the agent
    has, on the pane, for everything that reads its files; and a flag on
    the window, which is what the tab list at the bottom can see, so a
    fenced tab wears a lock beside its number."""
    home = home_of(command)
    tm.set_option(pane, "@sticky_home", home)
    tm.ok("set-option", "-w", "-t", pane, "@sticky_fenced",
          "1" if home else "")


def typed_store() -> str:
    """A directory somebody types for the images, or "" if they gave up.
    Asked again with the reason when it is one a build cannot use."""
    while True:
        outcome, typed = prompt_line("  keep them in> ", "",
                                     complete=complete_path)
        if outcome != "save" or not typed.strip():
            return ""
        target = os.path.abspath(os.path.expanduser(typed.strip()))
        why = store_unfit(target)
        if not why:
            return target
        print(f"  {why}")


def store_unfit(target: str) -> str:
    """Why images cannot be kept in `target`, or "" if they can."""
    at = target
    while at != "/" and not os.path.exists(at):
        at = os.path.dirname(at)
    kind = filesystem_of(at)
    if kind in NETWORK_FS:
        return (f"{target} is on a network filesystem ({kind}), where "
                f"builds fail")
    if not os.path.isdir(at) or not os.access(at, os.W_OK | os.X_OK):
        return f"{at} is not a directory you can write to"
    try:
        free = shutil.disk_usage(at).free
    except OSError as exc:
        return str(exc)
    if free < BUILD_ROOM:
        return (f"{target} is on a disk with {free / 1024 ** 3:.1f} GB "
                f"free: too little to build in")
    return ""


def heading(text: str) -> None:
    """Set a new question apart from what is on screen above it.

    A question that follows an answer in the same pane reads as more of
    the screen that was just answered. A line of its own, in the colour of
    things that wait for you, says that this one is new."""
    width = max(20, min(terminal_width() - 4, 76))
    print(f"\n  {COL_PENDING}{BOLD}{text}{RESET}\n"
          f"  {COL_PENDING}{'─' * width}{RESET}\n", flush=True)


def make_room(fence, can_ask: bool = True, first: bool = False) -> str:
    """Before a build: where the images are kept, when that is a question.
    What stands in the way, or "".

    It is one when the disk they are on is nearly full - asked first and
    not after, because the build finds out by failing, ten minutes in and
    forty lines from the bottom - and before the `first` image on a
    machine, whatever room there is: images are gigabytes, they stay, and
    the disk an engine picks by itself is the system's or your home's,
    where room is often what there is least of. Enter keeps them where
    they are if that can work, and otherwise takes the roomiest disk. An
    old store is left where it is - a tab may be running from it - and
    named, so that it can be deleted when none is.
    """
    if not fence or not fence.keep_id or sys.platform != "linux":
        return ""
    root, free = store_room(fence)
    if free is None:
        return ""
    short = free < BUILD_ROOM
    asking = can_ask and sys.stdin.isatty()
    if not short and not (first and asking):
        return ""
    others = [(path, room) for path, room in store_candidates()
              if filesystem_of(os.path.dirname(path)) != ""
              and not _same_disk(path, disk_of(root)
                                 if os.path.exists(root) else None)]
    nearly = (f"{fence.cli} keeps its images in {root}, on a disk with "
              f"{free / 1024 ** 3:.1f} GB free: too little to build in")
    if not others:
        return (f"{nearly}. Free some, or name a directory on a local disk "
                f"with room: sticky-chat sandbox --fix DIR") if short else ""
    if not asking:
        return f"{nearly}. " + elsewhere(root)[0].upper() + elsewhere(root)[1:]
    heading("A question before the build: where to keep the images")
    shown = others[:5]
    if short:
        print(f"  {nearly}.\n  Keep them somewhere else on this machine?\n")
    else:
        print(f"  {fence.cli} would keep its images in {root}, on a disk "
              f"with {free / 1024 ** 3:.0f} GB free.\n  An image is a few "
              f"GB, and each rebuild needs that much again for a while.\n")
        print(f"    k  keep them there  {DIM}(Enter){RESET}")
    for n, (path, room) in enumerate(shown, 1):
        print(f"    {n}  {path}  {DIM}{room / 1024 ** 3:.0f} GB free{RESET}")
    print("    p  a path you type")
    print("    n  leave them, and do not build\n")
    answer = ask("  which", "/".join(
        [*([] if short else ["k"]),
         *(str(n) for n in range(1, len(shown) + 1)), "p", "n"]))
    if answer == "k" and not short:
        return ""
    if answer == "p":
        target = typed_store()
        if not target:
            return f"{nearly}; nothing was built"
    elif answer.isdigit() and 1 <= int(answer) <= len(shown):
        target = shown[int(answer) - 1][0]
    else:
        return f"{nearly}; nothing was built"
    problem = move_store(fence, target)
    if problem:
        return problem
    print(f"\n  sticky: {fence.cli} now keeps its images in {target}.\n"
          f"  The old store, {root}, is not deleted: remove it once no tab "
          f"runs from it.\n")
    return ""


class NotBuilt(str):
    """Why a build was not started, as against why one failed: an answer
    that was no, or a store no build can use. A tab nobody asked a fence
    for opens without one on the first and stops on the second."""


def build_when_ready(fence, image: str, can_ask: bool = True,
                     extra: list[str] | None = None, quiet: bool = False,
                     tm: Tmux | None = None, saying: str = "") -> str:
    """Build `image` for `fence`, after what has to be settled before any
    build: the store mended, then where the images are kept, then
    `saying` said, then the build. What went wrong, or "" - a `NotBuilt`
    when it was before the build began.

    Every build goes through here - a tab that is the first to need the
    image, `sandbox --build`, the prompt `C-g B` opens, an answered
    request - because each of them is as likely as the next to be the
    first build on a machine, and what is asked before that one is the
    same whoever is about to build. The first is when the engine has no
    image of ours at all: neither the shared one nor the one to be built.

    Without `can_ask` nothing is asked and nothing is written, and a disk
    too full to build on is still said. `tm` is the server of the prompt
    this runs in, which is kept open for as long as the build takes.
    """
    stay_open(tm)
    cli = fence.cli
    first = not (image_built(DEFAULT_IMAGE, cli) or image_built(image, cli))
    problem = ((offer_store_fix(fence) if can_ask else "")
               or make_room(fence, can_ask, first=first))
    if problem:
        return NotBuilt(problem)
    if saying:
        print(saying, flush=True)
    return build_image(image, cli, quiet=quiet, extra=extra)


def offer_store_fix(fence, asked: bool = False) -> str:
    """Before a build: mend what would make it fail in a rootless engine's
    storage - images kept on a network drive, or an account with one user
    id and an engine not told to make do with it.

    Asked, because it writes a file in your configuration; Enter means yes,
    because the build about to start cannot work otherwise. `asked` is
    `sandbox --fix`, which is the yes already. What went wrong, or "".
    """
    if not fence or not fence.keep_id or sys.platform != "linux":
        return ("nothing to fix: only a rootless podman's storage is set "
                "up from here") if asked else ""
    kind = store_on_network(fence)
    ids = ids_unset(fence)
    if not kind and not ids:
        return ("nothing to fix: the image store is on a local disk and "
                "set up for your account") if asked else ""
    # Where it is, unless that is the trouble.
    target = store_target() if kind else store_place(fence)[0]
    if not target:
        return move_store(fence)
    if not asked and not kind:
        # One id, and the store where it should be: nothing to decide.
        # The build cannot work otherwise, the agent gets no more rights
        # by it than you have, and the file that was there is kept - so
        # it is done, and said.
        conf = store_place(fence)[1]
        problem = move_store(fence, target)
        print(f"  {problem}" if problem else
              f"  {DIM}Set {fence.cli} up for this machine, where your "
              f"account has one user id: every file in the box is yours, "
              f"and the agent is root inside it (but gets no extra "
              f"rights outside the box). Written to {conf}.{RESET}\n",
              flush=True)
        return problem
    if not asked:
        # Said as what it means for you, not as what the engine lacks: the
        # question is whether to let a file be written, and what is
        # different afterwards.
        conf = store_place(fence)[1]
        heading(f"A question before the build: setting {fence.cli} up")
        lines = []
        if kind:
            lines += [
                f"{fence.cli} keeps its images in your home, which is on a "
                f"network drive ({kind}). Builds fail there.",
                f"They would be kept in {target} instead, on this machine's "
                f"own disk.", ""]
        if ids:
            lines += [
                f"{fence.cli} cannot unpack an image for your account as "
                f"this machine is set up, so the build would fail.",
                "An image holds files of several system accounts, and this "
                "machine has given your account no spare ids to stand in "
                "for them.",
                f"{fence.cli} can be told to make every file in the box "
                f"yours instead. The agent is then root inside the box; "
                f"outside the box that is your own account, with no more "
                f"rights than you have now.", ""]
        lines += [
            f"This writes {conf}"
            + (", keeping the file that is there as .before-sticky."
               if os.path.exists(conf) else "."),
            "Nothing else on the machine changes, and n leaves it as it "
            "is and does not build."]
        width = max(40, terminal_width() - 4)
        for line in lines:
            for part in wrap(line, width, 6) if line else [""]:
                print(f"  {part}")
        print()
        if ask(f"  set {fence.cli} up this way?", "y/n") != "y":
            return (f"{fence.cli} was left as it is, and cannot build the "
                    f"image that way")
    problem = move_store(fence, target)
    print(f"sticky: {problem}" if problem else
          f"sticky: {fence.cli} now keeps its images in {target}"
          + (", set up for an account with one user id" if ids else ""),
          file=sys.stderr)
    return problem


# How long to wait for a container to go before respawning the pane over it,
# and how long the polite signal gets before the one tmux itself would send.
DRAIN_WAIT = 6.0
DRAIN_FIRST = 2.0


def parent_of(pid: int) -> int:
    """The process that started this one. Zero if it cannot be asked.

    Through `ps`, because macOS has no `/proc` - and this is asked a handful
    of times on one path, not in a loop.
    """
    try:
        done = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return 0
    said = done.stdout.strip()
    return int(said) if said.isdigit() else 0


def inside_pane(tm: Tmux, pane: str) -> bool:
    """Whether we are running in the pane we are about to restart.

    The one thing a tab cannot do is move itself: restarting the pane kills
    everything in it, this process included, halfway through - which left a
    tab running in a container that sticky believed was on the host, unable
    to be told apart from one that had never moved. Asked of the process
    tree rather than of `TMUX_PANE`, which a key binding sets to the pane it
    was pressed in and would refuse the one caller that is safe.
    """
    try:
        target = int(tm.fmt(pane, "#{pane_pid}") or 0)
    except (RuntimeError, ValueError):
        return False
    if target <= 1:
        return False
    pid = os.getpid()
    for _ in range(64):                 # a tree, not a cycle; but be sure
        if pid == target:
            return True
        pid = parent_of(pid)
        if pid <= 1:
            return False
    return False


def hand_over(tm: Tmux, pane: str, args, want) -> int:
    """Have tmux do the move, because we are standing in the pane.

    The same thing `C-g B` does: the server runs it, so the process keeping
    the books is not the one being killed. Everything that was said on the
    command line is said again, including which client to talk to - found
    here if it was not given, so that the message still lands on a screen.
    """
    client = args.client or ""
    if not client:
        try:
            client = (tm.run("list-clients", "-F", "#{client_name}")
                      .splitlines() or [""])[0].strip()
        except RuntimeError:
            client = ""
    again = [self_path(), "refence", "--sandbox", want.name,
             "--socket", tm.socket, "--pane", pane]
    if client:
        again += ["--client", client]
    if getattr(args, "anyway", False):
        again.append("--anyway")
    if getattr(args, "again", False):
        again.append("--again")
    if getattr(args, "say", None):
        again += ["--say", args.say]
    if getattr(args, "did", None):
        again += ["--did", args.did]
    if getattr(args, "sandbox_image", None):
        again += ["--sandbox-image", args.sandbox_image]
    for word in getattr(args, "sandbox_arg", None) or []:
        again += ["--sandbox-arg", word]
    if getattr(args, "project", None):
        again += ["--project", args.project]
    tm.ok("run-shell", "-b", " ".join(shell_quote(word) for word in again))
    return 0


def drain(tm: Tmux, pane: str) -> bool:
    """Stop what a pane is running, politely, and wait for it to be gone.

    For one thing only: the pane of a boxed tab runs a container client, and a
    client asked to stop forwards that to the container while a client killed
    outright leaves it running. So the pane is told to hold its place first -
    without `remain-on-exit` the pane would close the moment its command
    exits, taking the tab with it before there is anything to put back.

    Nothing in here names an engine, and nothing needs to: it signals the
    pane's own process, and docker's client and podman's both pass a signal on
    to what they are attached to. That was checked rather than assumed, by
    unboxing a podman tab and finding the container gone with it.

    True if it went. False if it is still there after `DRAIN_WAIT`, and the
    caller respawns over it anyway: a stuck container is worth one `rm` of
    yours, not a tab that refuses to move.

    The namespace fence needs none of this and is not harmed by it. Its pane
    process *is* the sandbox, and `--die-with-parent` means the pid namespace
    goes when bwrap does - including under the SIGKILL `respawn-pane -k`
    would have sent anyway, which is the one signal a docker client does not
    survive usefully. So the conclusion for bwrap is that a signal here is
    enough and nothing is ever left running. What it is not is graceful: the
    signal goes to the pane's pid, which is bwrap, and the agent is a child
    in a pid namespace of its own, so what reaches the agent is the kernel's
    SIGKILL a step later rather than our SIGTERM. The conversation is copied
    before any of this starts, so what that can cost is the turn in flight -
    which a respawn interrupts either way.
    """
    tm.ok("set-option", "-p", "-t", pane, "remain-on-exit", "on")
    try:
        pid = int(tm.fmt(pane, "#{pane_pid}") or 0)
    except (RuntimeError, ValueError):
        return False
    if pid <= 1:
        return False
    # Two signals, because which one works depends on what is in the pane.
    # An agent takes SIGTERM and shuts down; an interactive shell ignores it
    # outright, and a shell that ignores it is a container that stays up. Then
    # SIGHUP, which is what tmux sends when a pane is closed, and which every
    # shell answers - the reason closing a boxed tab has always reaped its
    # container while stopping one politely did not.
    started = time.time()
    for when, what in ((0.0, signal.SIGTERM), (DRAIN_FIRST, signal.SIGHUP)):
        while time.time() - started < when:
            if gone(tm, pane):
                return True
            time.sleep(0.15)
        try:
            os.kill(pid, what)
        except OSError:
            return True                 # already gone
    while time.time() - started < DRAIN_WAIT:
        if gone(tm, pane):
            return True
        time.sleep(0.15)
    return False


def gone(tm: Tmux, pane: str) -> bool:
    """Whether the pane's command has ended. True if the pane itself has."""
    try:
        return tm.fmt(pane, "#{pane_dead}").strip() == "1"
    except RuntimeError:
        return True


def move_blocked(want, image: str, command: str, project: str,
                 extra: list) -> tuple[str, bool]:
    """Why a tab cannot move behind `want` as things are, or "" - and
    whether it is only that the image has not been built, which a build
    mends.

    Asked before anything is killed: a pane respawned on a command that is
    not there dies, and a dead pane takes its window and the sidebar with
    it.
    """
    if not want.needs:
        return "", False
    why = unavailable(want)
    if why:
        return f"no box for this tab: {why}", False
    if not want.uses_image:
        return "", False
    # Of this engine, which is the question docker's answer cannot stand in
    # for: the two keep separate stores, so a machine that has built the
    # image for docker has not built it for podman.
    if not image_built(image, want.cli):
        return (f"{image} is not built for {want.cli} yet. The command "
                f"that builds it: `{build_hint(image, want.name)}`"), True
    program = (shlex.split(inner_command(command)) or [""])[0]
    if program and not runs_in_image(image, program, extra, want.cli):
        # The whole word, path and all: a tab running
        # `/Users/you/bin/claude` is not asking for the `claude` the image
        # has, and saying "no claude in it" of an image that has one sends
        # you looking in the wrong place.
        return (f"{image} has no {program} in it: add it to "
                f"{dockerfile_path(image)}, then build the image with this "
                f"command: `{build_hint(image, want.name)}`"), False
    # A fence that runs the host's own programs answers the same question
    # off the path. It is asked all the same, and for the same reason: this
    # is the last moment at which the tab is still whole.
    return unreachable(want, command, project, extra) or "", False


def cmd_refence(args) -> int:
    """`refence`, for a key as well as for a shell.

    A key's command that ends with 1 has tmux write `'…' returned 1` on its
    message line, over the reason that was just put there. The reason is
    the thing to read, so from a key the refusal is said and not returned.
    """
    client = getattr(args, "client", None)
    try:
        code = move_tab(args)
    except Exception as exc:
        # A fault of sticky's own is the other way to "returned 1", and
        # from a key its traceback goes nowhere at all: kept, and said.
        if getattr(args, "say", None):
            try:
                tm = Tmux(args.socket)
                prefill(tm, claude_pane(tm, args.pane) or args.pane,
                        not_restarted(args.say,
                                      f"{type(exc).__name__}: {exc}"), 0)
            except Exception:
                pass
        if not client:
            raise
        said("refence failed:\n" + traceback.format_exc().rstrip())
        tell(Tmux(args.socket), client,
             f"the move failed ({type(exc).__name__}: {exc}); "
             f"the whole of it is in {said_log()}")
        return 0
    return 0 if code and client else code


# How much of what an answer did is said on the message line after the
# restart: a sentence or two, and the rest is on the review next time.
DID_SHOWN = 220


def not_restarted(saying: str, why: str) -> str:
    """What the agent is told when the restart that was to put an answer
    into effect did not happen: `saying` is what it would have been told
    after it, and `why` is what stopped the restart.

    The answer is written down by then and the request is gone, and the
    agent that asked is still there, waiting. Said nothing, it waits for
    good; told what it would have been told, it believes in a path it
    cannot open. So it hears both halves: what was decided, and that none
    of it holds until the tab restarts.
    """
    decided = (saying[len(RESTARTED):] if saying.startswith(RESTARTED)
               else saying)
    return ("sticky: your request was answered and the answer is written "
            "down, but this tab could not be restarted, so nothing has "
            "changed for you yet and what you had running still is. Why: "
            + why.rstrip(". ") + ". It takes effect when the tab next "
            "restarts (the user can do that with C-g B). What holds from "
            "then on: " + decided)


def move_tab(args) -> int:
    """Put a running tab behind a different fence, without closing it.

    `C-g B` boxes the tab you are in - the agent comes back inside a
    container - and `C-g b` brings it back out. Everything around it stays:
    the same window in the same place, the same sidebar pane, the same notes
    in the same store, the same conversation. tmux respawns the pane rather
    than opening a new tab, which is what keeps the pane id and with it
    every option and every pairing hung off it.

    What does not survive is the agent's process, because there is no moving
    a running one into a container: it restarts, resumes, and replays the
    conversation onto a fresh screen. So a turn in flight is interrupted, and
    the notes re-place themselves against the replay exactly as they do after
    `resume`. The conversation itself is carried over first - see
    `carry_history`, and the tab refuses to move rather than arrive without
    it.

    The move itself builds no image: a key you pressed should not go quiet
    for three minutes. An image that is not there yet is said in the prompt
    the key opens, which offers to build it there, where the build can be
    watched.
    """
    tm = Tmux(args.socket)
    pane = claude_pane(tm, args.pane) or args.pane
    if not pane or not tm.pane_exists(pane):
        tell(tm, args.client, "no tab here to move")
        return 1
    asked = (getattr(args, "sandbox", "") or "").strip().lower()
    if asked == "default":
        # What `C-g B` says, because the key cannot know which engine this
        # machine has: the sandbox chosen for new tabs, and where that is
        # none, the first one that works here. It used to say docker, which
        # on a machine with only podman was a key that could only refuse.
        chosen = remembered()
        asked = (chosen if chosen and chosen != OFF.name
                 else suggested_fence())
        if asked == OFF.name:
            tell(tm, args.client, "no sandbox is available on this machine: "
                                  "see sticky-chat sandbox")
            return 1
    want = fence_named(asked)
    if not want:
        die(f"say which fence to move to: {fence_choices()}")
    agent = agent_of(tm, pane)
    project = resolve_project(tm, pane, args.project)
    command = launched_as(tm, pane, agent)
    again = bool(getattr(args, "again", False)) and want is not OFF

    def refuse(why: str) -> int:
        """Say why the tab does not move - and, where the move was to put
        an answer into effect, say it to the agent that is waiting for
        that answer too, in the box it is still sitting at."""
        tell(tm, args.client, why)
        if getattr(args, "say", None):
            prefill(tm, pane, not_restarted(args.say, why), 0)
        return 1

    if fenced_by(command) == want.name and not again:
        tell(tm, args.client, "this tab is already running on your machine"
             if want is OFF else "this tab is already in a namespace"
             if want is BWRAP else f"this tab is already in a {want.name} box")
        return 0


    if getattr(args, "check", False) or getattr(args, "confirm", False):
        # The keys ask first, in the pane every prompt uses and with a yes
        # typed out: when the restart would end something, and always on
        # the way in, because what a box is let reach is the thing being
        # agreed to and a key pressed is not a list read.
        jobs, where = tab_jobs(tm, pane)
        losing = at_stake(jobs)
        if losing or want is not OFF:
            go = [self_path(), "refence", "--sandbox", want.name,
                  "--socket", tm.socket, "--pane", pane]
            if args.client:
                go += ["--client", args.client]
            if getattr(args, "anyway", False):
                go.append("--anyway")
            if getattr(args, "again", False):
                go.append("--again")
            if getattr(args, "check", False):
                try:
                    open_prompt(tm, [*go, "--confirm"], pane, "70%")
                except RuntimeError as exc:
                    tell(tm, args.client, f"could not ask: {exc}")
                return 0
            # What would stop the move is asked here, where there is a
            # pane to say it in and to build in: said afterwards it is one
            # line on tmux's message line, and gone with the next.
            image = (getattr(args, "sandbox_image", "")
                     or image_for(project))
            extra = list(getattr(args, "sandbox_arg", None) or [])
            why, unbuilt = move_blocked(want, image, command, project, extra)
            if unbuilt:
                # Without the command: it is what `y` does here.
                print(f"\n  {image} is not built for {want.cli} yet."
                      + (f"\n  It is this project's {PROJECT_NAME}."
                         if is_project_image(image) else "")
                      + "\n\n  Building it takes a few minutes, once for "
                        "this machine, and is shown here.")
                outcome, typed = prompt_line("\n  build it now? y/N> ", "")
                if outcome != "save" or typed.strip().lower() != "y":
                    return 0
                why = build_when_ready(want, image, tm=tm)
                if not why:
                    why, _ = move_blocked(want, image, command, project,
                                          extra)
            if why:
                print(f"\n  {COL_PENDING}The tab cannot move in:{RESET}")
                for line in wrap(why, max(40, terminal_width() - 4), 8):
                    print(f"  {line}")
                prompt_line("\n  Enter closes this> ", "")
                return 0
            if losing:
                print_jobs(losing, where, "This restarts the tab, which stops")
            elif want is not OFF:
                print(f"\n  {DIM}Nothing of yours is running in this tab: "
                      f"the restart stops only the agent, which resumes."
                      f"{RESET}")
            if want is not OFF:
                print_reach(want, project, agent.name, image)
            question = ("move the tab in" if want is not OFF
                        else "restart the tab")
            if losing:
                question += " and stop them"
            outcome, typed = prompt_line(f"\n  {question}? y/N> ", "")
            if outcome != "save" or typed.strip().lower() != "y":
                return 0
            tm.ok("run-shell", "-b", " ".join(shell_quote(w) for w in go))
            return 0

    image = getattr(args, "sandbox_image", "") or image_for(project)
    extra = list(getattr(args, "sandbox_arg", None) or [])
    why, _ = move_blocked(want, image, command, project, extra)
    if why:
        return refuse(why)

    session = tm.option(pane, "@sticky_session")
    # Which conversation to carry, from the three places that may know: what
    # the agent told us it called this one, what its command line asks for,
    # and the id we chose when the tab was made. The command line counts
    # because a tab that has been boxed before says `--resume <id>` on it,
    # and that is a better answer than a `tab-` key of ours.
    known = (tm.option(pane, "@sticky_agent_session")
             or session_named(command, agent))
    carried, problem = carry_history(agent, project, known or session,
                                     home_of(command),
                                     "" if want is OFF
                                     else agent_home(agent.name))
    if not carried and not getattr(args, "anyway", False):
        return refuse(f"{problem}; --anyway moves it anyway and starts a "
                      f"fresh conversation")

    fresh = refence(resume_command({"command": command, "agent": agent.name,
                                    "session": session,
                                    "agent_session": known,
                                    "continued": session.startswith("tab-")},
                                   agent),
                    want, project, agent, image, extra)
    make_home(fresh)
    rows = tm.option(pane, "@sticky_virtual_rows")
    virtual = int(rows) if rows.strip().isdigit() else 0
    launched = time.time()              # before the pane, as in `open_tab`
    if inside_pane(tm, pane):
        # From in here the next few lines would be cut short by their own
        # work: tmux does it instead.
        return hand_over(tm, pane, args, want)

    stuck = False
    if home_of(command):
        # Take the container with it. `respawn-pane -k` kills the pane's
        # process outright, and a container client killed outright does not
        # pass the signal on: the container keeps running with nothing
        # attached to it, and unboxing a tab twice would leave two behind.
        # Asked to stop instead, the client forwards it and `--rm` clears up -
        # podman's client as well as docker's, which is why `drain` has
        # nothing engine-shaped in it.
        stuck = not drain(tm, pane)
    try:
        tm.run("respawn-pane", "-k", "-c", project, "-t", pane,
               prime_rows(fresh, virtual) if virtual else fresh)
    except RuntimeError as exc:
        # The old process is already gone by now, so the tab is stopped
        # rather than moved. Say which, and put the pane's own behaviour
        # back: pressing the key again retries from the line still recorded
        # on it.
        tm.ok("set-option", "-p", "-u", "-t", pane, "remain-on-exit")
        tell(tm, args.client, f"the tab stopped and would not restart: {exc}")
        return 1
    tm.ok("set-option", "-p", "-u", "-t", pane, "remain-on-exit")
    tm.set_option(pane, "@sticky_agent_cmd", fresh)
    # The sidebar reads this every time it goes looking for what the agent
    # wrote down, rather than once at the start, so a tab that moves is read
    # in its new home from the next pass on.
    mark_fenced(tm, pane, fresh)
    mark_launch(tm, pane, agent, launched, known)
    if session:
        # The id goes into the record as well where the command line was the
        # one that knew it, so that a later `resume` asks for the same
        # conversation rather than the last one in the directory. Only when
        # there is one: an empty field would wipe what the record holds.
        #
        # A pane with no session of ours - a plain shell window in the
        # session - is boxed just the same and remembered by nobody, which is
        # what it was before.
        record_window(session, command=fresh,
                      **({"agent_session": known} if known else {}))
    # A container that would not stop is left running, and saying so is the
    # whole of the handling: the tab has moved, and what is left is one `rm`
    # that only you can decide to make. Named for the engine it was in rather
    # than the one it is going to, because the thing still running is the old
    # one and `docker ps` finds nothing a podman container left behind. Only
    # of a container at all: a namespace that would not stop politely is one
    # tmux's own kill takes, because `--die-with-parent` does not need our
    # cooperation.
    was = fence_named(fenced_by(command))
    engine = was.cli if was and was.cli else ""
    left = (f" - the container it was in would not stop, so it is still "
            f"running: {engine} ps") if stuck and engine else ""
    if again and fenced_by(command) == want.name \
            and getattr(args, "did", None):
        # Restarted to put an answer into effect: what the answer did is
        # the thing to read, and the restart is how it came about. Cut
        # short, because it is one line and a list of paths need not be.
        said = (f"{agent.short} restarted in its {want.name} fence: "
                + truncate(args.did, DID_SHOWN))
    elif again and fenced_by(command) == want.name:
        reach = ", ".join(f"{where} ({'read and write' if write else 'read'})"
                          for where, write in granted(project))
        said = (f"{agent.short} restarted in its {want.name} fence and "
                f"reaches this project" + (f" and {reach}" if reach else
                                           " and nothing else"))
    elif want is OFF:
        said = f"{agent.short} is back on your machine"
    elif want is BWRAP:
        said = (f"{agent.short} is in a namespace: this project and your "
                f"toolchain, and none of the rest of your home"
                + (" but what you granted it" if granted(project) else ""))
    else:
        # What was granted goes in with it, and was on the list just
        # agreed to: "nothing else" would be untrue of a tab with grants.
        said = (f"{agent.short} is in a {want.name} box: this project and "
                + ("what you granted it" if granted(project)
                   else "nothing else"))
    if not getattr(args, "quiet", False) or stuck:
        tell(tm, args.client, said + left)
    if getattr(args, "say", None):
        # Last of all, because it waits for the agent to come back up, and
        # neither the bookkeeping nor the message should wait with it.
        prefill(tm, pane, args.say)
    return 0


# How long each signal gets before the next one up. Short, because the
# escalation is the whole point: a thing that ignored SIGINT is not going to
# answer it five seconds later.
KILL_GRACE = 2.0


def running_under(top: int, tty: str = "") -> list[tuple[int, str]]:
    """Everything the pane is running, deepest first, as (pid, command).

    Descended from `top` by parentage rather than by process group, which is
    the entire reason this exists: the runaway that prompted it was a `node`
    three levels down in a group of its own, so the terminal's Ctrl-C went to
    the script and never to the thing actually running. A walk down the
    parent links finds it; a signal to the foreground group does not.

    Deepest first, so a parent cannot be told its child has gone and start
    another one. `top` itself is never in the list: it is the pane's own
    process, and killing that is killing the tab.

    Then anything else holding the pane's terminal, which catches the case
    parentage cannot: a job whose parent has exited is re-parented to pid 1
    and leaves the tree, but it keeps the tty it was started on. What
    escapes both is a child that detached from the terminal as well - a
    `setsid`, a daemon - and nothing about it says which tab it came from.
    That one is a `pkill` of yours; `--list` says what can be seen.
    """
    try:
        done = subprocess.run(["ps", "-axo", "pid=,ppid=,tty=,command="],
                              capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    kids: dict[int, list[tuple[int, str]]] = {}
    here: list[tuple[int, str]] = []
    want = (tty or "").replace("/dev/", "")
    for line in done.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid, where = int(parts[0]), int(parts[1]), parts[2]
        command = parts[3] if len(parts) > 3 else ""
        kids.setdefault(ppid, []).append((pid, command))
        if want and where == want and pid != top:
            here.append((pid, command))
    found: list[tuple[int, str]] = []
    rank: list[int] = [top]
    while rank:
        for kid, command in kids.get(rank.pop(), []):
            found.append((kid, command))
            rank.append(kid)
    found.reverse()
    seen = {pid for pid, _ in found}
    return found + [(pid, command) for pid, command in here
                    if pid not in seen]


def ours(pid: int) -> set[int]:
    """This process and everything it hangs off, by pid.

    `sticky-chat kill` run from a key binding is a child of the tmux server
    and never of the pane. Run from the pane itself - your own shell, or the
    agent's - it is a descendant of the very tree it is about to signal, and
    without this it kills itself halfway through and reports nothing.
    """
    mine = set()
    for _ in range(64):
        if pid <= 1 or pid in mine:
            break
        mine.add(pid)
        pid = parent_of(pid)
    return mine


def cmd_kill(args) -> int:
    """Stop what the tab is running, without stopping the tab.

    `C-g k`. Everything descended from the pane's own process goes - a test
    run, a build, a dev server, whatever the agent started and cannot get
    back out of - and the pane's own process stays, so an agent keeps its
    conversation and a shell keeps its history. For the tab itself there is
    tmux's own `prefix &`, and for the agent there is its own way out.

    Three signals in turn, because that is what the thing it was written for
    needed. SIGINT is the Ctrl-C that actually arrives: a tab that ignores
    the keystroke does so because the terminal sends it to one process group
    and the runaway is in another, and a signal addressed by pid has no such
    trouble. Then SIGTERM for what traps INT, then SIGKILL for what traps
    both. What survives all three is reported rather than retried.
    """
    tm = Tmux(args.socket)
    pane = claude_pane(tm, args.pane) or args.pane
    if not pane or not tm.pane_exists(pane):
        tell(tm, args.client, "no tab here to stop anything in")
        return 1
    try:
        top = int(tm.fmt(pane, "#{pane_pid}") or 0)
    except (RuntimeError, ValueError):
        top = 0
    if top <= 1:
        tell(tm, args.client, "cannot tell what that tab is running")
        return 1
    skip = ours(os.getpid())
    tree = [(pid, command)
            for pid, command in running_under(top, tm.fmt(pane, "#{pane_tty}"))
            if pid not in skip]
    if not tree:
        held = tm.fmt(pane, "#{pane_current_command}") or "nothing"
        tell(tm, args.client, f"nothing to stop: the tab is running {held} "
                              f"and nothing under it")
        return 0

    def named(pid: int, command: str) -> str:
        """A process the way somebody looking for it would say it."""
        words = shlex.split(command) if command else []
        for word in words:
            if word.startswith("-"):
                continue
            return os.path.basename(word)
        return str(pid)

    names = [named(pid, command) for pid, command in tree]
    if getattr(args, "list", False):
        for pid, command in tree:
            print(f"{pid:>7}  {command[:terminal_width() - 10]}")
        return 0
    if not getattr(args, "yes", False) and sys.stdin.isatty():
        print(f"{BOLD}stop {len(tree)}{RESET}  "
              f"{DIM}{', '.join(names[:6])}{RESET}")
        if not ask("stop them? [y/N] ", "n").lower().startswith("y"):
            return 0

    left = [pid for pid, _ in tree]
    for signal_now in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        for pid in left:
            try:
                os.kill(pid, signal_now)
            except OSError:
                pass                    # already gone, or not ours to signal
        until = time.time() + KILL_GRACE
        while time.time() < until:
            left = [pid for pid in left if alive(pid)]
            if not left:
                break
            time.sleep(0.1)
        if not left:
            break

    went = len(tree) - len(left)
    said = f"stopped {went}: {', '.join(names[:6])}"
    if len(names) > 6:
        said += f" and {len(names) - 6} more"
    if left:
        said += (f" - {len(left)} would not go, not even to KILL: "
                 f"{' '.join(str(pid) for pid in left)}")
    if not getattr(args, "quiet", False):
        tell(tm, args.client, said)
    return 0


def tab_jobs(tm: Tmux, pane: str) -> tuple[list[dict], str]:
    """What a tab is running, and a line about where it was looked for.

    Each job is `pid`, `age`, `command` and `fate`: what a restart of the
    tab does to it. In a container everything goes, because the container
    does. On the host a job that has left the tab's terminal is one the
    restart may not reach, and is said so - "may", because a pipe back to
    the agent ends it just the same and cannot be seen from here.
    """
    agent = agent_of(tm, pane)
    command = launched_as(tm, pane, agent)
    fence = fence_named(fenced_by(command)) if command else None
    if fence and fence.name in ("docker", "podman"):
        project = tm.option(pane, "@sticky_project") or ""
        box = box_of(fence.cli, pane, project)
        if not box:
            return [], (f"this tab's {fence.name} container could not be "
                        f"told from the others; a tab restarted with "
                        f"C-g b and C-g B can be")
        me = agent.command.split()[0] if agent.command else ""
        jobs = [{"pid": pid, "age": age, "command": line,
                 "fate": "the agent" if me and me in line.split()[0:2]
                 else "stops"}
                for pid, age, line in box_jobs(fence.cli, box)]
        return jobs, (f"inside the {fence.name} container: a restart "
                      f"replaces it, and everything in it stops")
    try:
        top = int(tm.fmt(pane, "#{pane_pid}") or 0)
    except (RuntimeError, ValueError):
        top = 0
    if top <= 1:
        return [], "cannot tell what that tab is running"
    tty = (tm.fmt(pane, "#{pane_tty}") or "").replace("/dev/", "")
    skip = ours(os.getpid())
    tree = [(pid, line) for pid, line in running_under(top, "/dev/" + tty)
            if pid not in skip]
    known: dict[int, tuple[str, str]] = {}
    if tree:
        try:
            done = subprocess.run(
                ["ps", "-o", "pid=,etime=,tty=", "-p",
                 ",".join(str(pid) for pid, _ in tree)],
                capture_output=True, text=True, timeout=20)
            for row in done.stdout.splitlines():
                parts = row.split()
                if len(parts) >= 3 and parts[0].isdigit():
                    known[int(parts[0])] = (parts[1], parts[2])
        except (OSError, subprocess.SubprocessError):
            pass
    jobs = []
    for pid, line in reversed(tree):
        age, where = known.get(pid, ("", tty))
        # Behind bwrap everything dies with its parent, detached or not.
        away = (fence is None or fence.name == OFF.name) and where != tty
        jobs.append({"pid": str(pid), "age": age, "command": line,
                     "fate": "likely stops" if away else "stops"})
    return jobs, ("on this machine, under the tab: a restart stops what is "
                  "on the tab's terminal")


# What an agent keeps beside itself that nobody would call a job.
AGENT_HELPERS = ("caffeinate",)


def at_stake(jobs: list[dict]) -> list[dict]:
    """The jobs a restart would cost you: not the agent, not its helpers."""
    return [job for job in jobs if job["fate"] != "the agent"
            and os.path.basename((job["command"].split() or [""])[0])
            not in AGENT_HELPERS]


def print_jobs(jobs: list[dict], where: str,
               title: str = "Jobs in this tab") -> None:
    wide = max(40, terminal_width() - 4)
    print(f"\n  {BOLD}{title}{RESET}  {DIM}({len(jobs)}){RESET}")
    for line in wrap(where, wide, 2):
        print(f"  {DIM}{line}{RESET}")
    print()
    if not jobs:
        print("  nothing is running")
    ages = max([len(job["age"]) for job in jobs] or [0])
    fates = max([len(job["fate"]) for job in jobs] or [0])
    for job in jobs:
        room = max(20, wide - 12 - ages - fates)
        print(f"  {job['pid']:>7}  {job['age']:>{ages}}  "
              f"{job['fate']:<{fates}}  {truncate(job['command'], room)}")


def print_reach(fence, project: str, agent_name: str,
                image: str = "") -> None:
    """What the tab will be let reach behind `fence`, under its headings."""
    wide = max(40, terminal_width() - 4)
    rows = reach(fence, project, agent_name, image)
    kind = {"bwrap": "namespace"}.get(fence.name, f"{fence.name} box")
    print(f"\n  {BOLD}In the {kind} this tab can reach{RESET}")
    names = max(len(head) for head, _, _ in rows if head != "not")
    hosts = [what for head, what, how in rows
             if head == "network" and how == "connect"]
    seen, said = "", False
    for head, what, how in rows:
        if head == "not" and seen != "not":
            print(f"\n  {BOLD}and cannot reach{RESET}")
        label = "" if head in (seen, "not") else head
        seen = head
        if head == "network" and how == "connect":
            # One wrapped line for the hosts: a default list is ten names,
            # and ten rows would push the question off a small pane.
            if said:
                continue
            said = True
            lines = wrap(", ".join(hosts), max(20, wide - names - 4), 8)
            for n, line in enumerate(lines):
                print(f"  {(label if not n else ''):<{names}}  {line}")
            continue
        text = f"{what}  {DIM}{how}{RESET}" if how else what
        if head == "not":
            print(f"  {truncate(text, wide)}")
            continue
        print(f"  {label:<{names}}  "
              f"{truncate(text, max(20, wide - names - 2))}")
    print(f"\n  {DIM}More is let in afterwards with C-g G, or when the agent "
          f"asks.{RESET}")


def cmd_jobs(args) -> int:
    """`C-g j`: what the tab is running, and what a restart would do to it.

    Asked before boxing, unboxing or granting a path, all of which restart
    the tab: the list says which of an afternoon's jobs that would end.
    Nothing is stopped from here; `C-g k` is the key for that.
    """
    tm = Tmux(args.socket)
    pane = claude_pane(tm, args.pane) or args.pane
    if not pane or not tm.pane_exists(pane):
        tell(tm, getattr(args, "client", None), "no tab here to look in")
        return 1
    if getattr(args, "ask", False):
        show = [self_path(), "jobs", "--wait", "--socket", tm.socket,
                "--pane", pane]
        try:
            open_prompt(tm, show, pane, "60%")
        except RuntimeError as exc:
            tell(tm, getattr(args, "client", None),
                 f"could not open the list: {exc}")
        return 0
    jobs, where = tab_jobs(tm, pane)
    print_jobs(jobs, where)
    if getattr(args, "wait", False):
        prompt_line(f"\n  {DIM}Enter or Esc closes; C-g k stops what a tab "
                    f"is running{RESET} ", "")
    return 0


def alive(pid: int) -> bool:
    """Whether a pid is still there. Signal zero asks without asking."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True                     # there, and not ours to signal
    return True


def cmd_auto(args) -> int:
    """Ask a tab to say `continue` when its agent stops of its own accord.

    The clock in the sidebar waits out a limit nobody chose. This is the
    other half of the same wish, and it has to be asked for: an agent that
    stops because it believes it has finished is usually right, and a tab
    that argued with that every time would be unusable.

    `C-g a` is five more and stacks, so twice is ten - a count rather than a
    switch because the honest version of "keep going" is "keep going for a
    while and then let me look". `C-g A` is the switch, for the times when
    you know it is an hour of work and you are going to bed, and pressing it
    again is how it stops: one key that means "not this" is better than a
    third binding nobody will remember.

    The count lives on the agent's pane, so the sidebar reads it on its next
    pass without being told, a reload keeps it, and `tmux show-options` can
    answer what a tab is about to do.
    """
    tm = Tmux(args.socket)
    pane = claude_pane(tm, args.pane) or args.pane
    if not pane or not tm.pane_exists(pane):
        tell(tm, args.client, "no agent tab here to carry on")
        return 1
    now = (tm.option(pane, "@sticky_autocontinue") or "").strip()
    was = int(now) if now.lstrip("-").isdigit() else 0

    if getattr(args, "off", False):
        left = 0
    elif getattr(args, "forever", False):
        # The toggle. Arming for ever is the one state somebody wants out of
        # in a hurry, and the key that put it there is the key to hand.
        left = 0 if was == AUTO_FOREVER else AUTO_FOREVER
    elif was == AUTO_FOREVER:
        # Already without end: adding five to that is not a thing, and
        # quietly turning it into five would be a reduction nobody asked for.
        tell(tm, args.client, f"{agent_of(tm, pane).short} is already "
                              f"carrying on until you say otherwise")
        return 0
    else:
        left = max(0, was) + max(1, int(getattr(args, "add", AUTO_STEP)
                                        or AUTO_STEP))

    if left:
        tm.ok("set-option", "-p", "-t", pane, "@sticky_autocontinue",
              str(left))
    else:
        tm.ok("set-option", "-p", "-u", "-t", pane, "@sticky_autocontinue")
    # Said out loud, because this is the tab agreeing to act while nobody is
    # watching it. The sidebar carries the same thing standing, on its own
    # row and in the footer.
    short = agent_of(tm, pane).short
    if left == AUTO_FOREVER:
        said = f"carrying {short} on until you say otherwise"
    elif left:
        said = (f"carrying {short} on {left} more "
                f"{'time' if left == 1 else 'times'}")
    else:
        said = f"{short} stops where it stops again"
    if not getattr(args, "quiet", False):
        tell(tm, args.client, said)
    return 0


def grant_plan(items: list[tuple[str, bool]], links: bool = True,
               progress=None) -> dict:
    """Everything an answer would let in, worked out before it is asked.

    For each path: where it really is, when that is somewhere else, and the
    places the links inside it lead. This is what the person answering is
    shown, so it is found first - a yes to a path whose links nobody had
    looked at is a yes to something unread.

    One row per place. An agent asks for what it has seen, and it sees the
    same directory under two names: `/media/default/x`, read, and the
    `/media/internal/nvme/x` that is, read and write. That is one directory
    and the stronger of the two answers, so it is one row saying so - and a
    path inside a directory that is already on the list with as much
    permission is no row at all.
    """
    asked = []
    for path, write in items:
        where = os.path.abspath(os.path.expanduser(path))
        asked.append((where, os.path.realpath(where), write,
                      not os.path.exists(where)))
    # The strongest answer asked of each real directory, under any name.
    mode: dict[str, bool] = {}
    for _, real, write, missing in asked:
        if not missing:
            mode[real] = mode.get(real, False) or write
    rows, named = [], set()
    for where, real, write, missing in asked:
        if missing:
            rows.append({"path": where, "write": write, "real": "",
                         "missing": True})
            continue
        # The link is the row where there is one: granting it brings the
        # directory it leads to as well, so the directory asked for by its
        # own name beside it would be the same row twice.
        if where == real and any(o_real == real and o_where != real
                                 for o_where, o_real, _, gone in asked
                                 if not gone):
            continue
        if where in named:
            continue
        named.add(where)
        rows.append({"path": where, "write": mode[real],
                     "real": real if real != where else "",
                     "missing": False})

    def reach(row):
        return [row["path"]] + ([row["real"]] if row["real"] else [])

    def inside(path, roots):
        return any(path == r or path.startswith(r.rstrip("/") + "/")
                   for r in roots)

    kept = [row for row in rows if row["missing"] or not any(
        other is not row and not other["missing"]
        and other["write"] >= row["write"]
        and inside(row["path"], reach(other))
        and row["path"] != other["path"]
        for other in rows)]
    places, stopped = {}, False
    if links:
        for row in kept:
            if row["missing"] or stopped:
                continue
            found, stopped = linked_places(row["path"], progress)
            for place in found:
                places[place] = places.get(place, False) or row["write"]
    taken = [path for row in kept if not row["missing"]
             for path in reach(row)]
    linked = [(place, write) for place, write in sorted(places.items())
              if not inside(place, taken)]
    return {"rows": kept, "linked": linked, "stopped": stopped}


# How many rows of a checklist are shown at a time, at most.
ROWS_SHOWN = 10

GROUP_HELD, GROUP_ASKED, GROUP_LINKED = (
    "granted now", "asked for", "reached by links inside those")


def plan_items(plan: dict, held: list | tuple = ()) -> list[dict]:
    """The plan and what the project already holds, as rows of one
    checklist: what is granted now, ticked; what was asked for, ticked; and
    where links inside those lead, not ticked.

    A row is `group`, `label`, `mode`, `note` and `on` - nothing in it is
    about paths, so the same list can hold a host or a repository - plus
    what applying it needs: `write`, `held`, `missing`. Something asked for
    that is already held with as much permission is the held row and no
    second one.
    """
    def mode(write):
        return "read+write" if write else "read"

    have = dict(held)
    items = [{"group": GROUP_HELD, "label": path, "mode": mode(write),
              "note": "", "on": True, "write": write, "held": True,
              "missing": False} for path, write in held]
    for row in plan["rows"]:
        if have.get(row["path"], False) >= row["write"] \
                and row["path"] in have:
            continue
        items.append({
            "group": GROUP_ASKED, "label": row["path"],
            "mode": mode(row["write"]),
            "note": ("(not there)" if row["missing"] else
                     f"= symlink to {row['real']}" if row["real"] else ""),
            "on": not row["missing"], "write": row["write"], "held": False,
            "missing": row["missing"]})
    for place, write in plan["linked"]:
        if place not in have:
            items.append({"group": GROUP_LINKED, "label": place,
                          "mode": mode(write), "note": "", "on": False,
                          "write": write, "held": False, "missing": False})
    return items


def new_first(items: list[dict]) -> list[dict]:
    """The rows with what is to be decided on top: what was asked for, where
    links lead, what was tried and refused - and under them what is held
    already, which is only there to be looked at or taken back."""
    def rank(item):
        if item["held"]:
            return 3
        if item["group"].endswith(GROUP_ASKED):
            return 0
        return 1 if item["group"] == GROUP_LINKED else 2
    return sorted(items, key=rank)


def item_lines(items: list[dict], checked: set | None = None,
               start: int = 0, page: int | None = None) -> list[str]:
    """The rows, numbered through, under the heading of their group.
    `page` rows from `start`, or all of them; a box when `checked` is given,
    ticked for the numbers in it."""
    shown = items[start:start + page] if page else items
    wide = max([len(item["mode"]) for item in items] or [0])
    lines, group = [], None
    for n, item in enumerate(shown, start + 1):
        if item["group"] != group:
            group = item["group"]
            lines.append(f"  {DIM}{group}{RESET}")
        box = "" if checked is None else (
            "    " if item["missing"] else
            f"[{'x' if n in checked else ' '}] ")
        lines.append(f"  {n:>3} {box}{item['mode']:<{wide}}  {item['label']}"
                     + (f"  {item['note']}" if item["note"] else ""))
    if page and len(items) > page:
        lines.append(f"  {DIM}showing {start + 1}-{start + len(shown)} of "
                     f"{len(items)}{RESET}")
    return lines


def numbers_in(text: str, top: int) -> set[int] | None:
    """The numbers somebody typed to tick rows: `3`, `1 4 7`, `2,5`, `3-6`.
    None if what was typed is not numbers at all, so that a letter is still
    an answer."""
    words = text.replace(",", " ").split()
    if not words:
        return None
    found: set[int] = set()
    for word in words:
        low, dash, high = word.partition("-")
        if not low.isdigit() or (dash and not high.isdigit()):
            return None
        found.update(range(int(low), int(high if dash else low) + 1))
    return {n for n in found if 1 <= n <= top}


def shared_folder(items: list[dict], checked: set) -> tuple[str, list[int]]:
    """A folder that would stand for two or more of the path rows that are
    not held yet - asked for, or where links lead, ticked or not - and the
    numbers of the rows it would replace. Empty when there is nothing
    worth offering.

    A tree of links asks for its ends one by one - a dataset, its cache,
    three checkpoints - and each is a row to read and a mount to keep. Where
    they sit under one folder, that folder says the same in one line. The
    common folder of all of them is offered when it is a real place of its
    own; failing that, the folder most of them are directly in. Never a
    home directory or anything above one, and never the top two levels of
    the disk: those are not a consolidation, they are the machine.
    """
    rows = [(n, item["label"]) for n, item in enumerate(items, 1)
            if not item.get("kind") and not item["held"]
            and not item["missing"] and os.path.isabs(item["label"])]
    if len(rows) < 2:
        return "", []
    home = os.path.expanduser("~")

    def fit(folder: str) -> bool:
        return (len(folder.strip("/").split("/")) >= 2
                and not (home + "/").startswith(folder.rstrip("/") + "/"))

    def under(folder: str) -> list[int]:
        return [n for n, path in rows
                if path == folder or path.startswith(folder + "/")]

    common = os.path.commonpath([path for _, path in rows])
    if any(path == common for _, path in rows):
        common = os.path.dirname(common)
    if fit(common):
        return common, under(common)
    parents: dict[str, int] = {}
    for _, path in rows:
        parent = os.path.dirname(path)
        parents[parent] = parents.get(parent, 0) + 1
    best = max(parents, key=lambda parent: (parents[parent], len(parent)))
    if parents[best] >= 2 and fit(best):
        return best, under(best)
    return "", []


def checklist(title: str, why: str, items: list[dict], warning: str = "",
              short_warning: str = "", asked: bool = False,
              add=None, stopped: bool = False,
              calm: str = "", now=None, widen=None) -> tuple[str, set]:
    """Show numbered rows with boxes and take one answer: `y`, `a`, `r`,
    `n`, or "" for later - and the numbers ticked when it was given.

    The one screen permissions are changed on, whatever they are
    permissions for. Rows that are `on` start ticked; typing numbers ticks
    and unticks; `y` applies what is ticked, `a` ticks everything first, `r`
    applies it read-only, `n` (or Esc, or `q`) changes nothing. `add`, when
    given, is called for `p` and returns rows to put on the list.

    `now`, when given, is called before every screen with the rows and the
    numbers ticked, and what it returns is said under the warning: for
    what only the ticks decide, which a warning written before the first
    screen cannot know. It may reword a row to match them.

    Typed and entered rather than a bare keypress, and taken only when it is
    exactly an answer: the screen can open by itself under the hands of
    somebody typing to the agent, and a sentence that begins with `y` must
    not open a disk. Enter on an empty line puts it off.

    Fitted to the pane, because a question whose first rows have scrolled
    off the top is a question about rows nobody can see: ten rows at a time
    at most, fewer in a short pane, and the short warning there too.
    """
    checked = {n for n, item in enumerate(items, 1) if item["on"]}
    start, note = 0, ""
    # The row that builds the image again, if this list has one. A package
    # ticked or taken back builds it whatever that row says, so the row is
    # ticked along with it, and let go again if the package is.
    build = next((n for n, item in enumerate(items, 1)
                  if item.get("kind") == "rebuild"), 0)
    along = False
    # The row that gives the project an image of its own, or takes it back
    # to the shared one: there when the list is an image tab's, and a
    # letter of its own either way, so that `s` is only ever an answer
    # where there is something to switch back from.
    own = next((n for n, item in enumerate(items, 1)
                if item.get("kind") == "own"), 0)
    back = bool(own) and items[own - 1].get("to") == "shared"
    while True:
        can = [n for n, item in enumerate(items, 1) if not item["missing"]]
        # Going back to the shared image builds nothing, and the package
        # rows ticked with it are not applied: no build goes along then.
        leaving = back and own in checked
        if build:
            forced = not leaving and any(
                item.get("kind") == "pkg" and (n in checked) != item["held"]
                for n, item in enumerate(items, 1))
            if forced and build not in checked:
                checked.add(build)
                along = True
            elif not forced and along:
                checked.discard(build)
                along = False
        fresh_writes = any(item["write"] and not item["held"]
                           for item in items)
        height = shutil.get_terminal_size().lines
        width = max(40, terminal_width() - 4)
        tight = height < 26
        head = ["" if not tight else None,
                f"  {BOLD}{title}{RESET}"
                + (f"  {DIM}({truncate(why, max(10, width - len(title) - 6))})"
                   f"{RESET}" if why else ""),
                "" if not tight else None]
        said = short_warning if tight and short_warning else warning
        # The warning is about a restart, and is shown while what is
        # ticked would cause one. A list whose only change is to the
        # network restarts nothing - the gate reads its list again by
        # itself - and a warning about lost jobs over it is a reason to
        # refuse something harmless. `calm` is said then instead.
        restarts = any(
            item.get("kind") not in ("host", "repo", "ref", "all")
            and not item["missing"] and (n in checked) != item["held"]
            for n, item in enumerate(items, 1))
        if calm and not restarts:
            warn = [f"  {DIM}{line}{RESET}" for line in wrap(calm, width, 3)]
        else:
            warn = [f"  {COL_PENDING}{line}{RESET}"
                    for line in wrap(said, width, 4)] if said else []
            # Lines of its own, so that it is never the part a long
            # warning is cut short by.
            warn += [f"  {COL_PENDING}{line}{RESET}" for line in
                     wrap(now(items, checked) if now else "", width, 3)]
        if stopped:
            warn.append(f"  {COL_PENDING}You stopped the search for links, "
                        f"so there may be more.{RESET}")
        held = {n for n, item in enumerate(items, 1) if item["held"]}
        parts = [f"{len(checked - held)} new",
                 f"{len(checked & held)} kept"]
        if held - checked:
            parts.append(f"{len(held - checked)} taken back")
        keys = [f"  y  apply: {', '.join(parts)}",
                "  a  tick everything and apply"]
        if fresh_writes:
            keys.append("  r  apply, but what is new read-only")
        keys.append("  n  refuse the request, change nothing   (Esc, q)"
                    if asked else "  n  change nothing   (Esc, q)")
        if tight:
            keys.append("  number + Enter  tick or untick: 12, 3 11 14, 2-5")
        else:
            keys.append("  number + Enter  tick or untick that row: 12 for "
                        "row 12,")
            keys.append("                  3 11 14 for several, 2-5 for a "
                        "range")
        if add:
            keys.append("  p  add a path")
        folder, inside = shared_folder(items, checked) if widen else ("", [])
        if folder:
            keys.append(f"  c  one folder instead of {len(inside)} rows: "
                        f"{truncate(folder, max(20, width - 44))}  "
                        f"{DIM}(you can edit it){RESET}")
        if build:
            keys.append(f"  b  tick or untick: {items[build - 1]['label']} "
                        f"(row {build})")
        if own:
            keys.append(f"  s  tick or untick: back to the {SHARED_NAME} "
                        f"(row {own})" if back else
                        f"  o  tick or untick: a {PROJECT_NAME} for this "
                        f"project (row {own})")
        fixed = [line for line in head if line is not None] + warn + keys
        page = max(3, min(ROWS_SHOWN, height - len(fixed) - 9))
        pages = len(items) > page
        if pages:
            keys.append(f"  m  show the next {page} rows")
        keys.append(f"  {DIM}Enter alone decides later{RESET}")
        if note:
            keys.append(f"  {COL_PENDING}{note}{RESET}")
        start = start if start < len(items) else 0
        gap = [] if tight else [""]
        print("\033[2J\033[H", end="")
        print("\n".join([*(line for line in head if line is not None),
                         *item_lines(items, checked, start,
                                     page if pages else None),
                         *gap, *warn, *(gap if warn else []), *keys, *gap]))
        outcome, typed = prompt_line("  answer> ", "")
        if outcome == "cancel":
            return "q", checked
        if outcome != "save":
            return "", checked
        typed, note = typed.strip().lower(), ""
        picked = numbers_in(typed, len(items))
        if picked is not None:
            checked ^= {n for n in picked if n in can}
            continue
        if typed == "m" and pages:
            start = start + page if start + page < len(items) else 0
            continue
        if typed == "b" and build:
            if leaving:
                note = f"nothing is built on the way back to the {SHARED_NAME}"
            elif build in checked and along:
                note = "a package change builds the image anyway"
            else:
                checked ^= {build}
            continue
        if own and typed == ("s" if back else "o"):
            checked ^= {own}
            continue
        if typed == "c" and folder:
            # The folder is a suggestion: it comes filled in, to be made
            # deeper or shallower, and what it then covers is what is
            # unticked - not what the suggestion would have covered.
            print("\n  One folder in place of the rows under it. Edit it "
                  "to take in more or less.  (Esc cancels)\n")
            outcome, chosen = prompt_line("  folder> ", folder,
                                          complete=complete_path)
            chosen = os.path.abspath(os.path.expanduser(chosen.strip())) \
                if outcome == "save" and chosen.strip() else ""
            if not chosen:
                continue
            covered = [n for n, item in enumerate(items, 1)
                       if not item.get("kind") and not item["held"]
                       and (item["label"] == chosen
                            or item["label"].startswith(chosen + "/"))]
            writes = any(items[n - 1]["write"] for n in covered)
            outcome, mode = prompt_line(
                "  write too? " + ("Y/n> " if writes else "y/N> "), "")
            said_mode = mode.strip().lower()
            write = outcome == "save" and (
                said_mode.startswith("y") or (writes and not said_mode))
            fresh = [item for item in widen(chosen, write) or []
                     if not any(item["label"] == old["label"]
                                and item["write"] == old["write"]
                                for old in items)]
            if not any(item["label"] == chosen and not item["missing"]
                       for item in fresh):
                note = f"{truncate(chosen, 40)} could not be added"
                continue
            for item in fresh:
                items.append(item)
                if item["on"]:
                    checked.add(len(items))
            checked -= set(covered)
            note = (f"{len(covered)} row{'s' if len(covered) != 1 else ''} "
                    f"unticked: {truncate(chosen, 40)} covers them")
            continue
        if typed == "p" and add:
            for item in add() or []:
                if not any(item["label"] == old["label"] for old in items):
                    items.append(item)
                    if item["on"]:
                        checked.add(len(items))
            continue
        if typed == "a":
            # Everything there is to allow - which a build for its own
            # sake, or a change of image, is not: those are done when they
            # were asked for or ticked, and not by a key that means "yes
            # to all of it".
            apart = {n for n, item in enumerate(items, 1)
                     if item.get("kind") in ("rebuild", "own")
                     and not item.get("asked")}
            return "a", (set(can) - apart) | (checked & apart)
        if typed == "r" and not fresh_writes:
            typed = "y"
        if typed in ("", "y", "r", "n", "q"):
            return typed, checked
        note = f"“{typed[:20]}” is not one of the answers above"


def image_words(project: str, image: str, items: list[dict],
                checked: set, unbuilt: str = "") -> str:
    """What the ticks on a review would do to the image `project` runs
    in, which is `image` now: a sentence for under the warning, or "".

    Asked before every screen, because it is the ticks that decide which
    image is built and for whom: a package ticked rebuilds the shared
    environment image for every project on it, and the same package
    ticked beside the row that branches off builds an image for this
    project alone. A build ticked for its own sake and a held package
    unticked are builds too, and are counted here as they are in
    `settle_image`.

    The build row is reworded to name the image it would build. And a
    project that had an image of its own before gets that one back with
    the list it was left with: the package rows on the screen are the
    shared image's, so the list that comes back is spelled out here.

    `unbuilt` names the engine `image` has not been built for, where that
    is so: a project that branched off under podman has no image of its
    own in docker's store, and a docker tab of it cannot restart on one.
    Ticks that build it mend that, and ticks that do not are warned.
    """
    to, change, build = "", False, None
    for n, item in enumerate(items, 1):
        kind, ticked = item.get("kind"), n in checked
        if kind == "own" and ticked:
            to = item["to"]
        elif kind == "rebuild":
            build, change = item, change or ticked
        elif kind == "pkg" and ticked != item["held"]:
            change = True
    if build:
        build["label"] = (f"build the {PROJECT_NAME}" if to == "project"
                          else f"build the {image_name(image)} again")
    others = (" Only this tab restarts now: other tabs of this project "
              "pick it up when they next restart.")
    if to == "shared":
        return (f"Switching back to the {SHARED_NAME} builds nothing"
                + (": the package and build rows ticked here are not "
                   "applied" if change else "") + "." + others)
    if to == "project" and kept_image(project):
        had = ", ".join(packages(project_image(project)))
        return (f"This project gets back the {PROJECT_NAME} it had "
                f"before, with the package list it had then ("
                f"{had or 'no extra packages'}) and not the shared list "
                f"shown here"
                + ("; what is ticked here changes that list, and the image "
                   "is built for this project alone, which takes a few "
                   "minutes" if change else "") + "." + others)
    if to == "project":
        return ((f"What is ticked builds a {PROJECT_NAME} for this project "
                 f"alone, which takes a few minutes; the {SHARED_NAME} is "
                 f"not rebuilt." if change else
                 f"This project gets a {PROJECT_NAME}: the {SHARED_NAME} "
                 f"as it is now under a second name, or a build of a few "
                 f"minutes where that cannot be had.") + others)
    if change:
        return (f"What is ticked rebuilds the {image_name(image)} first, "
                + ("which only this project's tabs run in"
                   if is_project_image(image) else
                   "for every fenced tab on this machine that runs in it")
                + ", which takes a few minutes.")
    if unbuilt:
        return (f"The {image_name(image)} this tab would restart on is not "
                f"built for {unbuilt} yet. Tick the build as well (b), or "
                f"the change is written down and the tab is not restarted.")
    return ""


def apply_items(project: str, items: list[dict], checked: set,
                read_only: bool = False, net: str = "") -> dict:
    """Make the project's list what is ticked. What was `granted`, what was
    `withdrawn`, what was asked for and `refused`, and any `problem`.

    A held row unticked is taken back; a row not held and ticked is
    granted, read-only if that was the answer; anything else is left as it
    is, so an answer that changes nothing writes nothing. Rows for a host or
    a repository go to the gate `net` names, and are reported apart, because
    they change nothing a restart is needed for.
    """
    done = {"granted": [], "withdrawn": [], "refused": [], "problem": "",
            "net": [], "net_withdrawn": [], "packages": [],
            "packages_removed": [], "shm": "", "rebuild": False,
            "own": "", "inapplicable": []}
    for n, item in enumerate(items, 1):
        ticked = n in checked and not item["missing"]
        if item.get("kind") == "own":
            # Which image the project runs in: "project" or "shared".
            # Only noted, like a package, and for the same reason.
            if ticked:
                done["own"] = item["to"]
            elif item.get("asked"):
                done["refused"].append(item["label"])
            continue
        if item.get("kind") == "rebuild":
            if ticked:
                done["rebuild"] = True
            elif item.get("asked", True):
                done["refused"].append(item["label"])
            continue
        if item.get("kind") == "shm":
            if ticked and not item["held"]:
                done["shm"] = item["size"]
            elif item["held"] and not ticked:
                done["shm"] = done["shm"] or "default"
            elif not ticked:
                done["refused"].append(item["label"])
            continue
        if item.get("kind") == "pkg":
            # Only noted here: the image is built by whoever asked, who has
            # somewhere to show a build that takes minutes.
            if ticked and not item["held"]:
                done["packages"].append(item["label"])
            elif item["held"] and not ticked:
                done["packages_removed"].append(item["label"])
            elif not ticked:
                done["refused"].append(item["label"])
            continue
        if item.get("kind") in ("host", "repo", "ref", "all"):
            # The gate reads its list again by itself: nothing restarts.
            what = apply_net(net, item, ticked, read_only) if net else ""
            said = f"{item['label']} ({item['mode']})"
            if what == "granted":
                done["net"].append(
                    f"{item['label']} (fetch)" if read_only
                    and item["kind"] == "repo" else said)
            elif what == "withdrawn":
                done["net_withdrawn"].append(item["label"])
            elif not ticked and item["group"].endswith("asked for"):
                done["refused"].append(item["label"])
            continue
        if item["held"]:
            if not ticked and revoke(project, item["label"]):
                done["withdrawn"].append(item["label"])
        elif ticked:
            write = item["write"] and not read_only
            problem = grant(project, item["label"], write)
            if problem:
                done["problem"] = f"{item['label']}: {problem}"
                return done
            done["granted"].append((item["label"], write))
        elif item["group"] == GROUP_ASKED:
            done["refused"].append(item["label"])
    if done["own"] == "shared":
        # The package rows on this list were the project-specific
        # environment image's, which is being left: what was ticked there
        # is not carried over onto the shared one, where it would be a
        # rebuild for every project that nobody was shown.
        done["refused"] += done["packages"]
        done["packages"], done["packages_removed"] = [], []
        done["rebuild"] = False
    return done


# How the agent is told of an answer that restarted its tab. By name,
# because a restart that then does not happen has to take it back off.
RESTARTED = ("sticky: your access changed and this tab was restarted, so "
             "anything you had running is stopped. ")


def outcome_text(done: dict, restarted: bool, linked_left: int = 0) -> str:
    """What to tell the agent about its request, in one line: what it has
    now, what was taken back, and what it asked for and did not get.

    One line because it goes into an input box, where a newline is either
    a send or a mess. Long lists are counted rather than spelled out: the
    agent can look, and the line is for a person to read before sending.
    """
    def some(paths, cap=6):
        return ", ".join(paths[:cap]) + (f" and {len(paths) - cap} more"
                                         if len(paths) > cap else "")

    parts = []
    if done["granted"]:
        parts.append("You can now reach: " + some(
            [f"{path} ({'read+write' if write else 'read-only'})"
             for path, write in done["granted"]]) + ".")
    if done["withdrawn"]:
        parts.append("Access was withdrawn from: "
                     + some(done["withdrawn"]) + ".")
    if done.get("net"):
        parts.append("The network now lets you reach: "
                     + some(done["net"]) + ".")
    if done.get("net_withdrawn"):
        parts.append("Network access was withdrawn from: "
                     + some(done["net_withdrawn"]) + ".")
    if done.get("shm"):
        parts.append("Shared memory (/dev/shm) is now "
                     + ("the default" if done["shm"] == "default"
                        else "up to " + done["shm"]) + ".")
    which = done.get("which") or "image"
    if done.get("own") == "project":
        parts.append(f"This project now has a {PROJECT_NAME}: packages "
                     f"you ask for are installed in it alone, and it no "
                     f"longer changes when the {SHARED_NAME} does.")
    if done.get("own") == "shared":
        parts.append(f"This project is back on the {SHARED_NAME}.")
    if done.get("rebuild"):
        parts.append(f"The {which} was built again.")
    if done.get("packages"):
        parts.append(f"Installed in the {which}: "
                     + some(done["packages"]) + ".")
    if done.get("packages_removed"):
        parts.append(f"Removed from the {which}: "
                     + some(done["packages_removed"]) + ".")
    if done["refused"]:
        parts.append("Not approved: " + some(done["refused"]) + ".")
    if done.get("inapplicable"):
        # Asked for, and no row to answer it with in this kind of tab.
        parts.append("Not applicable in this tab: "
                     + "; ".join(done["inapplicable"]) + ".")
    if linked_left:
        parts.append(f"{linked_left} place"
                     f"{'s' if linked_left != 1 else ''} that links inside "
                     f"lead to {'was' if linked_left == 1 else 'were'} not "
                     f"approved; those links will not resolve.")
    if restarted:
        return RESTARTED + " ".join(parts)
    if done.get("net") or done.get("net_withdrawn"):
        return ("sticky: your access changed. " + " ".join(parts)
                + " Nothing was restarted; what you had running still is.")
    return ("sticky: your access request was answered. " + " ".join(parts)
            + " Nothing changed and nothing was restarted; carry on "
              "without these or say what you need them for.")


def settle_image(project: str, fence, done: dict, can_ask: bool = True,
                 tm: Tmux | None = None) -> str:
    """Make the image `project` runs in what an answer said: packages in
    or out, a build for its own sake, and which of the two kinds of image
    it is. Empty when it is done, or when there was nothing to do.

    One image is touched and never both. A project on the shared
    environment image changes the shared list and builds the shared
    image; a project that has branched off changes its own list and
    builds its own image, from its own Dockerfile - and the shared one,
    and every other project's, is neither read for that nor written.

    Branching off builds nothing where nothing has to be built. The first
    project-specific environment image is the shared one under a second
    name, when the shared one is there and holds what its list says: the
    same layers, and a tag that stays on them when the shared name moves
    on to a newer build. With a package in the same answer, or no shared
    image that can be taken at its word, it is built. A project that had
    one before gets that one back as it was left.

    Nothing is written down before the image is there: the list once an
    image holds it, and which image the project runs in once there is
    such an image to run in. A build that fails, or a pane closed while
    it runs, leaves every file as it was and the request still waiting.
    """
    own, cli = done.get("own", ""), fence.cli

    def build(image: str, wanted: list[str]) -> str:
        return build_when_ready(
            fence, image, can_ask, extra=wanted, quiet=not can_ask, tm=tm,
            saying=f"\n  {BOLD}building the {image_name(image)} for {cli} "
                   f"with: {' '.join(wanted) or 'no extra packages'}{RESET}"
                   f"\n  this takes a few minutes, and the tab restarts "
                   f"after it\n")

    if own == "shared":
        # Back onto an image that has to be there to be restarted on. Its
        # list is as the shared image has it: nothing of the project's
        # goes over.
        if not image_built(DEFAULT_IMAGE, cli):
            problem = build(DEFAULT_IMAGE, packages())
            if problem:
                return problem
        use_project_image(project, False)
        return ""
    change = bool(done["packages"] or done["packages_removed"]
                  or done["rebuild"])
    if not own and not change:
        return ""
    image = project_image(project) if own else image_for(project)
    kept = kept_image(project)
    # What the list starts from: the image's own, or - for a project
    # branching off for the first time - the shared one's as it is now.
    base = packages(image) if not own or kept else packages()
    wanted = list(dict.fromkeys(
        [name for name in base if name not in done["packages_removed"]]
        + done["packages"]))
    made = False
    if own:
        problem = branch_recipe(project)
        if problem:
            return problem
        if not change and kept:
            made = image_built(image, cli)
        elif not change:
            held = installed_packages(DEFAULT_IMAGE, cli)
            made = (image_built(DEFAULT_IMAGE, cli) and held is not None
                    and sorted(held) == sorted(base)
                    and tag_image(DEFAULT_IMAGE, image, cli))
    if not made:
        problem = build(image, wanted)
        if problem:
            return problem
    set_packages(wanted, image)
    if own:
        use_project_image(project)
    return ""


def cmd_grant(args) -> int:
    """Let a project's fenced agent reach more of the host, now.

    A fence holds the project and nothing else, and what an agent turns out
    to need is found out halfway through: the dataset on the shared drive,
    the sibling checkout it has to read. The kernel has no "ask me when it
    tries" - a namespace's mounts and a container's volumes are settled when
    it starts - so the nearest honest thing is this: the path goes on the
    project's list, and the tab you are in is restarted behind the same
    fence with the list applied. Same window, same notes, same conversation,
    resumed; what the agent had running in there is stopped, exactly as
    `C-g B` does, and the review says so before it asks.

    Three ways in. A path on the command line is granted - read-only unless
    `--write`, with the places its links lead as well under `--links`. `C-g
    G` (`--ask`) opens the review in a floating pane: what the agent asked
    for with `sticky-request`, or a path you type, shown with where each
    really is and where its links lead, and answered y, a, r or n.
    `--approve` is that answer given without the pane, for a script.

    With no path it says what the project holds, and `--revoke` takes one
    back and restarts the tab the same way - a grant that stayed mounted
    until the next restart would be a revoke that had not happened. A tab
    that is not fenced has nothing to restart: the path is written down for
    the day one is, and said so.
    """
    tm = Tmux(args.socket) if args.socket else None
    pane = (claude_pane(tm, args.pane) or args.pane) if tm else None
    if tm and pane and not tm.pane_exists(pane):
        pane = None
    project = (resolve_project(tm, pane, args.project) if tm
               else os.path.abspath(args.project or os.getcwd()))
    client = getattr(args, "client", None)
    agent = agent_of(tm, pane) if tm and pane else None
    command = launched_as(tm, pane, agent) if agent else ""
    fence = fenced_by(command) if command else ""
    fenced = bool(fence) and fence != OFF.name

    def say(message: str) -> None:
        if tm:
            tell(tm, client, message)
        else:
            print(f"sticky: {message}", file=sys.stderr)

    def restart(done: str, saying: str = "") -> int:
        """Put the list on the tab, or say why there is nothing to do."""
        if not fenced:
            say(done + (" - this tab is not fenced, so nothing restarts"
                        if pane else
                        " - fenced tabs opened from now on have it"))
            return 0
        # The move `C-g B` makes, to the fence the tab is already behind.
        # Handed to tmux rather than done here: this may be running in a
        # floating pane that closes the moment it is clicked away from, and
        # a restart cut off halfway is a tab with no agent in it.
        again = [self_path(), "refence", "--sandbox", fence, "--again",
                 "--socket", tm.socket, "--pane", pane, "--project", project]
        if client:
            again += ["--client", client]
        if saying:
            again += ["--say", saying]
        if done:
            # What was done, for you: said when the tab is back, in place
            # of a line that only says it restarted.
            again += ["--did", done]
        tm.ok("run-shell", "-b", " ".join(shell_quote(w) for w in again))
        return 0

    if getattr(args, "ask", False):
        # The key: the review, in the floating pane every other prompt of
        # sticky's uses.
        if not tm or not pane:
            return 1
        review = [self_path(), "grant", "--review", "--socket", tm.socket,
                  "--pane", pane, "--project", project]
        if client:
            review += ["--client", client]
        try:
            open_prompt(tm, review, pane, "70%")
        except RuntimeError as exc:
            say(f"could not open the prompt: {exc}")
        return 0

    home = ((tm.option(pane, "@sticky_home") or home_of(command))
            if tm and pane else "")
    waiting = requests_for(home, project)
    approve = (getattr(args, "approve", None) or "").strip().lower()

    def counting(seen: int) -> None:
        print(f"\r  looking for links inside: {seen} entries "
              f"(Ctrl-C stops the search)   ", end="", flush=True)

    who = agent.short if agent else "the agent"

    def typed_path() -> list[dict]:
        """`p`: a path somebody types, as rows for the list."""
        print(f"\n  Let {who} reach which path?  (Esc cancels)\n")
        outcome, typed = prompt_line("  path> ", "", complete=complete_path)
        if outcome != "save" or not typed.strip():
            return []
        outcome, mode = prompt_line("  write too? y/N> ", "")
        write = outcome == "save" and mode.strip().lower().startswith("y")
        return plan_items(grant_plan([(typed.strip(), write)],
                                     progress=counting))

    def finish(done: dict, linked_left: int = 0) -> int:
        """After an answer: say it, restart if anything changed, and put
        the outcome in the agent's box."""
        if done["problem"]:
            say(done["problem"])
            return 1
        rebuilt = bool(done["packages"] or done["packages_removed"]
                       or done["rebuild"] or done["own"])
        if rebuilt:
            # Which image this answer is about, said by its kind: the one
            # the project is moving to, where it is moving.
            tag = project_image(project)
            done["which"] = image_name(
                tag if done["own"] == "project" else DEFAULT_IMAGE
                if done["own"] == "shared" else image_for(project))
            problem = settle_image(project, fence_named(fence), done,
                                   not approve, tm)
            if problem:
                print(f"\n  {problem}\n")
                # Not "nothing changed" where something did: paths and
                # network rows are written down before the build starts.
                rest = ((" Paths you ticked are written down and apply "
                         "when the tab next restarts."
                         if done["granted"] or done["withdrawn"] else "")
                        + (" Network rows are in effect."
                           if done["net"] or done["net_withdrawn"] else ""))
                say(f"the {done['which']} was not "
                    + ("made" if done["own"] == "project" else "rebuilt")
                    + ", the tab was not restarted, and the request is "
                      "still waiting: " + problem.splitlines()[0] + rest)
                if not approve:
                    prompt_line("  Enter closes this> ", "")
                return 1
        if done["shm"]:
            set_shm(done["shm"])
        for request in waiting:
            settle(request)
        changed = bool(done["granted"] or done["withdrawn"] or rebuilt
                       or done["shm"])
        told = bool(waiting or done["withdrawn"] or rebuilt or done["shm"])
        if not changed:
            say("network: " + ", ".join(
                [*done["net"], *(f"{label} withdrawn"
                                 for label in done["net_withdrawn"])])
                if done["net"] or done["net_withdrawn"]
                else "refused: nothing was granted" if done["refused"]
                else "nothing changed")
            if waiting and tm and pane:
                # The agent is still there, waiting to hear: no restart
                # happened, so the box is on screen now.
                prefill(tm, pane, outcome_text(done, False), 0)
            return 0
        parts = []
        if done["granted"]:
            parts.append(f"{project} may now reach " + ", ".join(
                f"{path} ({'read+write' if write else 'read'})"
                for path, write in done["granted"]))
        if done["withdrawn"]:
            parts.append("taken back: " + ", ".join(done["withdrawn"]))
        if done["shm"]:
            parts.append("shared memory is " + ("the default again"
                         if done["shm"] == "default" else done["shm"]))
        which = done.get("which", "image")
        others = ("other tabs of this project pick it up when they next "
                  "restart")
        if done["own"] == "project":
            parts.append(f"this project now runs on a {PROJECT_NAME} "
                         f"({tag}); {others}")
        if done["own"] == "shared":
            parts.append(f"this project is back on the {SHARED_NAME}; "
                         f"{others}; its {PROJECT_NAME} ({tag}) is kept, "
                         f"not deleted")
        if done["rebuild"]:
            parts.append(f"the {which} was built again")
        if done["packages"]:
            parts.append(f"the {which} now has "
                         + ", ".join(done["packages"]))
        if done["packages_removed"]:
            parts.append(f"the {which} no longer has "
                         + ", ".join(done["packages_removed"]))
        return restart("; ".join(parts),
                       outcome_text(done, True, linked_left)
                       if told and fenced else "")

    if getattr(args, "review", False) or approve:
        why = "; ".join(dict.fromkeys(r["why"] for r in waiting if r["why"]))
        held = granted(project)
        plan = grant_plan(asked_for(waiting),
                          progress=None if approve else counting)
        items = plan_items(plan, held)
        gate = net_of(command)
        wanted = list(dict.fromkeys(
            target for request in waiting
            for target in request.get("net", [])))
        boxed = fenced and fence_named(fence).uses_image
        asked_pkgs = list(dict.fromkeys(
            name for request in waiting
            for name in request.get("pkgs", [])))
        asked_shm = next((request["shm"] for request in reversed(waiting)
                          if request.get("shm")), "")
        asked_own = any(request.get("own") for request in waiting)
        asked_rebuild = any(request.get("rebuild") for request in waiting)
        # What was asked for that means nothing in this kind of tab, each
        # with its reason: no row can answer it, so the agent is told.
        skipped: list[str] = []
        image = image_for(project)
        # The engine this tab's image is not there for, if it is not: the
        # tab runs in one it was started on, and would restart on this.
        unbuilt = ""
        if boxed:
            cli = fence_named(fence).cli
            unbuilt = "" if image_built(image, cli) else cli
            items += shm_items(asked_shm)
            items += package_items(
                asked_pkgs, asked_rebuild,
                installed_packages(image, fence_named(fence).cli), image)
            # Asked for by a project that already has one is nothing to
            # answer: the row there is the one that switches back.
            items += own_items(project, asked_own)
        else:
            # A namespace runs this machine's own programs, and a tab on
            # the host is the host: there is no image to add anything to,
            # and no shared memory but the machine's.
            if asked_pkgs:
                say("packages asked for (" + ", ".join(asked_pkgs) + ") are "
                    "this machine's own in this tab: install them yourself")
                skipped.append(
                    "this tab runs the machine's own programs: there is no "
                    "image to add " + ", ".join(asked_pkgs) + " to, and the "
                    "user has to install it on the machine")
            if asked_rebuild:
                skipped.append("this tab runs in no image, so there is "
                               "none to build again")
            if asked_own:
                skipped.append(f"this tab runs in no image, so there is no "
                               f"{PROJECT_NAME} to give this project")
            if asked_shm:
                skipped.append("shared memory is the machine's here, with "
                               "no limit of sticky's to raise")
        if gate:
            items += net_items(gate, wanted)
        elif wanted:
            skipped.append("the network is not restricted in this tab: "
                           + ", ".join(t for _, t, _ in wanted)
                           + " should be reachable as it is")
        answerable = bool(asked_for(waiting) or (gate and wanted) or (
            boxed and (asked_pkgs or asked_shm or asked_rebuild
                       or asked_own)))
        if skipped and not answerable:
            # Nothing in it that a review could answer: said, and not
            # left waiting behind a question about something else.
            for request in waiting:
                settle(request)
            say("nothing to answer: " + "; ".join(skipped))
            if tm and pane:
                prefill(tm, pane, outcome_text(
                    {"granted": [], "withdrawn": [], "refused": [],
                     "inapplicable": skipped}, False), 0)
            return 0
        items = new_first(items)
        if approve:
            if not waiting:
                say("nothing is waiting to be answered")
                return 1
            answer = approve
            checked = {n for n, item in enumerate(items, 1)
                       if not item["missing"] and (
                           item["held"]
                           or (answer in ("y", "a", "r")
                               and item["group"].endswith(GROUP_ASKED))
                           or (answer == "a"
                               and item["group"] == GROUP_LINKED))}
        else:
            if not items:
                items = typed_path()
                if not items:
                    return 0
            # How many jobs that is, counted now: "running jobs" is easy
            # to read past, and "3 jobs" is an afternoon's training run.
            running = ""
            if fenced and tm and pane:
                count = len(at_stake(tab_jobs(tm, pane)[0]))
                if count:
                    running = (f" {count} job{'s are' if count > 1 else ' is'}"
                               f" running in it now (C-g j lists them).")
            answer, checked = checklist(
                f"{who} asks for access" if waiting
                else f"Permissions of {os.path.basename(project) or project}",
                why, items,
                "Applying a change to paths restarts this tab. The "
                "conversation resumes, but everything the agent started in "
                "it is stopped: running jobs, watchers, scheduled checks."
                + running
                + (" Network rows take effect at once." if gate else "")
                if fenced else "",
                "A change to paths restarts this tab and stops what the "
                "agent started in it." + running if fenced else "",
                asked=bool(waiting), add=typed_path,
                widen=lambda path, write: plan_items(grant_plan(
                    [(path, write)], progress=counting)),
                stopped=plan["stopped"],
                calm=("What is ticked now does not restart the tab, and "
                      "nothing running in it is stopped"
                      + (": network rows take effect at once." if gate
                         else ".")) if fenced else "",
                # What a tick does to the image, and to which image, is
                # said for the ticks as they are.
                now=(lambda rows, ticks: image_words(project, image, rows,
                                                     ticks, unbuilt))
                if boxed else None)
        if answer == "":
            return 0
        if answer in ("n", "q"):
            checked = {n for n, item in enumerate(items, 1) if item["held"]}
        done = apply_items(project, items, checked, read_only=answer == "r",
                           net=gate)
        done["inapplicable"] = skipped
        left = len([1 for n, item in enumerate(items, 1)
                    if item["group"] == GROUP_LINKED and n not in checked])
        return finish(done, left if done["granted"] else 0)

    path = (args.path or "").strip()
    if not path:
        held = granted(project)
        if not held:
            print(f"sticky: {project} is granted nothing beyond itself")
        for where, write in held:
            print(f"  {'read+write' if write else 'read      '}  {where}")
        return 0
    if args.revoke:
        if not revoke(project, path):
            say(f"{path} was not granted to {project}")
            return 1
        return restart(f"{path} is taken back")
    # The links are looked for only when they were asked for: it is a walk
    # of the whole tree, and a plain grant says nothing about them.
    plan = grant_plan([(path, args.write)],
                      links=getattr(args, "links", False))
    if plan["rows"][0]["missing"]:
        say(f"no such path: {plan['rows'][0]['path']}")
        return 1
    items = plan_items(plan)
    done = apply_items(project, items,
                       {n for n, item in enumerate(items, 1)})
    if done["problem"]:
        say(done["problem"])
        return 1
    if not tm:
        print("\n".join(item_lines(items)))
    return restart(f"{project} may now reach " + ", ".join(
        f"{where} ({'read+write' if write else 'read'})"
        for where, write in done["granted"]))


def cmd_sandbox(args) -> int:
    """Say what a fenced tab would run in, and build what it needs.

    Three things worth knowing before a tab opens in one: whether this
    machine can run a container at all, whether the image has been built,
    and where the agent's home is - because that home is where a login
    lives, and deleting it is how you log a sandboxed agent out.

    "Whether the image has been built" stopped being one question when there
    was more than one engine. docker and podman keep separate image stores, so
    the same tag is two images and a machine can perfectly well have one of
    them and not the other: every fence reports its own, and `--build` takes
    the name of the engine to fill - or, given none, fills the one a new tab
    would open in, which on a machine with a single engine is the only answer
    there was.

    `--build` is the image, and an image belongs to a container: the namespace
    fence has nothing to build, which is most of why it is here.
    """
    if getattr(args, "set", None):
        fence = fence_named(args.set)
        if not fence:
            die(f"no such sandbox: {args.set} (one of {fence_choices()})")
        remember(fence.name)
        print(f"sticky: new tabs default to {fence.name}")
        return 0
    if getattr(args, "build", None) is not None:
        fence = engine_named(args.build)
        if not fence:
            die(f"nothing to build for {args.build}: it runs no container "
                f"(one of {', '.join(f.name for f in FENCES if f.cli)})")
        why = unavailable(fence)
        if why:
            die(why)
        image = args.sandbox_image or DEFAULT_IMAGE
        problem = build_when_ready(fence, image)
        if problem:
            die(problem)
        print(f"sticky: built {image} for {fence.cli}")
        return 0
    if getattr(args, "net", None):
        if args.net not in ("on", "off"):
            die("--net takes on or off")
        set_net(args.net == "on")
        print("sticky: new container tabs have no network except through "
              "the gate: the agent's own service and what you approve "
              "(C-g G)" if args.net == "on" else
              "sticky: new tabs have an open network; anything the agent "
              "can read it can send anywhere")
        return 0
    if getattr(args, "shm", None):
        if args.shm != "default" and not valid_shm(args.shm.lower()):
            die("--shm takes a size such as 512m or 32g, or default")
        set_shm(args.shm)
        print("sticky: container tabs get " + (shm_setting() or "8g of "
              "shared memory with a GPU and the engine's 64 MB without")
              + (" of shared memory" if shm_setting() else "")
              + "; a running tab has it from its next restart")
        return 0
    if getattr(args, "attribution", None) is not None:
        if not args.attribution.strip():
            die("--attribution takes your wording, off, or default")
        print(f"sticky: fenced Claude tabs end their commits with "
              f"{set_attribution(args.attribution)}; a running tab picks "
              f"it up when it next restarts")
        return 0
    if getattr(args, "fix", False):
        fence = engine_named("")
        if isinstance(args.fix, str):
            # Somewhere you named: the disk the store is on is full, or the
            # one sticky would pick is. Nothing is copied - the next build
            # fills the new store, and the old one is yours to delete.
            if not fence or not fence.keep_id:
                die("only a rootless engine's store is moved: podman")
            target = os.path.abspath(os.path.expanduser(args.fix))
            why = store_unfit(target)
            if why:
                die(why)
            old, _ = store_place(fence)
            problem = move_store(fence, target)
            if problem:
                die(problem)
            print(f"sticky: {fence.cli} now keeps its images in {target}. "
                  f"Build there with `sticky-chat sandbox --build "
                  f"{fence.name}`; a running tab stays on its old image "
                  f"until it restarts."
                  + (f" The old store, {old}, is not deleted: remove it "
                     f"once no tab runs from it." if old and
                     os.path.realpath(old) != os.path.realpath(target)
                     else ""))
            return 0
        problem = offer_store_fix(fence, asked=True)
        if problem:
            die(problem)
        return 0

    image = args.sandbox_image or DEFAULT_IMAGE
    # "off because you said off" and "off because nobody has said" are not
    # the same answer, and what to do next is the difference: the suggestion
    # is named so that turning a fence on is a line to copy rather than a
    # thing to look up.
    suggested = "" if remembered() else suggested_fence()
    # What a new tab really gets: with no answer on record that is the
    # first fence that works here, and not "no sandbox".
    said = (f"default for new tabs: {remembered()}" if remembered() else
            f"no default chosen; new tabs use {suggested}, the first that "
            f"works here" if suggested and suggested != OFF.name else
            "no default chosen and none available; new tabs run without a "
            "sandbox")
    print(f"{BOLD}sandbox{RESET}  {DIM}{said}{RESET}")
    if suggested and suggested != OFF.name:
        print(f"         {DIM}to keep it that way, or choose another: "
              f"sticky-chat sandbox --set {suggested}{RESET}")
    print()
    for fence in FENCES:
        why = unavailable(fence)
        if why:
            # One grey line, and the reason is the whole of it. What a fence
            # would have reached and what it costs to keep are things to
            # weigh about a fence you can choose; of one you cannot they are
            # three lines to read past. The line after it, where there is
            # one, is still the reason: which setting said no, and whose it
            # is to change.
            # `unavailable (why)`, in one sentence: the word first, because
            # it is the answer, and the reason in brackets after it. A
            # program's own prefix comes off - "bwrap: " under a row already
            # named bwrap - and where the setting behind it can be read, that
            # goes in the same brackets.
            width = max(40, terminal_width() - 12)
            reason = why.removeprefix(f"{fence.needs}: ")
            hint = what_to_do(fence, why)
            said = f"unavailable ({reason}{'; ' + hint if hint else ''})"
            rows = wrap(said, width, 3) or [said]
            print(f"{DIM}  {fence.name:<8} {rows[0]}{RESET}")
            for more in rows[1:]:
                print(f"{DIM}  {'':<8} {more}{RESET}")
            continue
        if fence is OFF:
            print(f"  {fence.name:<8} {fence.blurb}")
            continue
        width = max(40, terminal_width() - 12)
        state = "ready" if fence.tested else "ready (not yet verified)"
        built = not fence.uses_image or image_built(image, fence.cli)
        if fence.uses_image:
            # Asked of this engine and not of the machine: each keeps its
            # own store, so one's answer says nothing about the other's.
            state += ", image built" if built else (
                f", image not built; run: sticky-chat sandbox --build "
                f"{fence.name}")
        print(f"  {fence.name:<8} {fence.blurb}")
        print(f"  {'':<8} {state}")
        # Then the only check that counts: start it, once, around a
        # throwaway project, and see a file come back owned by you. Only a
        # fence that could open a tab right now.
        if built:
            tried = try_out(fence, CLAUDE, image)
            for line in wrap("tested just now: works" if not tried else
                             f"tested just now: failed: {tried}", width, 3):
                print(f"  {'':<8} {line}")
        notes = store_notes(fence)
        if gpu_note(fence):
            notes.insert(0, gpu_note(fence))
        if fence.keep_id and one_uid(fence.cli):
            notes.insert(0, "the agent runs as root inside the container, "
                            "which corresponds to your own account on the "
                            "host (this account has a single uid)")
        for note in [*notes, fence.costs]:
            for line in wrap(note, width, 3) if note else []:
                print(f"  {'':<8} {DIM}{line}{RESET}")
    for note in fence_notes():
        for n, line in enumerate(wrap(note, max(40, terminal_width() - 6), 3)):
            print(f"  {DIM}{' ' if n else chr(0x2022)} {line}{RESET}")
    print(f"\n  images    built from {dockerfile_path()}")
    # The projects that have branched off, or did: one line each, with
    # which engines hold the image, because each keeps its own store.
    own = project_images()
    if own:
        print(f"\n  {PROJECT_NAME}s")
    engines = [fence for fence in FENCES
               if fence.uses_image and not unavailable(fence)]
    for project, tag, used in own:
        built = [fence.name for fence in engines
                 if image_built(tag, fence.cli)]
        print(f"    {project}  {tag}  "
              + (f"built for {', '.join(built)}" if built else "not built")
              + ("" if used else f"; not in use, the project is on the "
                                 f"{SHARED_NAME}"))
    # Only the ones that have one. A home is made the first time a tab of
    # that agent is fenced, and an empty list is the honest answer before
    # any has been.
    for name in AGENTS:
        home = agent_home(name)
        if os.path.isdir(home):
            print(f"  {name:<9} home {home}")
    return 0


def start_asks(args, tty: bool) -> bool:
    """Whether `sticky-chat start` has a question left and somebody to ask.

    A tab is three decisions, and from the command line two of them used to
    be made for you in silence: the agent was always claude, whatever else
    was installed, and the fence was whatever the choice file said. Both are
    questions the new-tab prompt asks, so `start` asks them too - the same
    prompt, with whatever the command line already answered printed rather
    than asked.

    What is left out, and why:

    - no terminal, no question. This is the path a key binding takes through
      `run-shell`, a login item takes at boot and a script takes anywhere,
      and `prompt_line` needs a tty to go raw on. Nothing is asked, and the
      answers are the ones `start` always used.
    - `--agent` and `--sandbox` together answer both, so there is nothing to
      ask about. One of them answers one line and the other is still asked.
    - `--agent-cmd` says exactly what to run, which is a more specific answer
      than a profile name; the agent line would be asking about something
      already settled.
    - `--no-ask` for when a terminal is there and the questions are not
      wanted: the defaults, in silence, as before.
    - `--ask-here` means ask, and ask about the project as well. It is what
      the floating prompt runs.
    """
    if getattr(args, "ask_here", False):
        return True
    if not tty or getattr(args, "no_ask", False):
        return False
    if getattr(args, "agent_cmd", None):
        return not getattr(args, "sandbox", None)
    return not (getattr(args, "agent", None)
                and getattr(args, "sandbox", None))


def cmd_start(args) -> int:
    tm = Tmux(args.socket)
    binary = self_path()
    if getattr(args, "ask", False):
        return open_project_prompt(tm, binary, args)
    if start_asks(args, sys.stdin.isatty()):
        source = getattr(args, "source_pane", None)
        here = agent_of(tm, source).name if source else DEFAULT_AGENT
        # The project line only when this is the prompt. From a command line
        # the path was just typed, so it is printed where it would have been
        # asked - and `--agent-cmd` settles the agent line with whatever the
        # profile would have been, because the command is the real answer.
        project, chose, fenced = ask_project(
            tm, source, args.dir,
            ask_where=bool(getattr(args, "ask_here", False)),
            agent=(getattr(args, "agent", None)
                   or (here if getattr(args, "agent_cmd", None) else "")),
            fence=getattr(args, "sandbox", None) or "")
        if not project:
            return 0                    # cancelled: nothing was opened
        # Answered, so it is not a default any more: `fence_tab` takes an
        # explicit answer over anything the tab beside it was running.
        args.sandbox = fenced
        if chose != here:
            # Only when it is a change. Taking the answer the prompt opened
            # with would read as "--agent was given", and that is what stops
            # a tab inheriting the flags of the one it was opened beside.
            args.agent = chose
    else:
        project = os.path.abspath(args.dir or os.getcwd())
    if not os.path.isdir(project):
        die(f"not a directory: {project}")
    config = write_config(binary)
    if args.local:
        os.makedirs(os.path.join(project, ".sticky"), exist_ok=True)

    extra = list(getattr(args, "claude_args", None) or [])
    inherited = ""
    source = getattr(args, "source_pane", None)
    # Which agent is in the pane, and with it every difference between one
    # agent and the next. A tab opened from a running one takes that tab's
    # profile unless told otherwise, so `C-g c` beside a Gemini tab opens
    # another Gemini tab rather than quietly falling back to Claude.
    agent = require_agent(getattr(args, "agent", None)
                          or (agent_of(tm, source).name if source else ""))
    if not agent.tested:
        # Say which part is unproven where that is known. "Untested" over a
        # profile that has in fact been started and resumed reads as a
        # warning about the wrong thing.
        print(f"sticky: the {agent.name} profile is not fully tested: "
              f"{agent.caveat}." if agent.caveat else
              f"sticky: nobody has run sticky-chat on the {agent.name} "
              f"profile: what is in it was read off {agent.label}'s own "
              f"documentation rather than tried. Expect to fix it.",
              file=sys.stderr)
    asked_for = bool(getattr(args, "agent", None))
    if source and not extra and not args.agent_cmd and not asked_for:
        # Opened from a running tab: the same agent with the same arguments,
        # but not the same conversation. The id belongs to the tab still
        # running it, and the agent will not open it twice.
        #
        # Unless a profile was named. `C-g c` means "another one like this",
        # and inheriting the command line is how it keeps the flags; an
        # agent named at the prompt means "that one, not whatever I am in",
        # and inheriting there gave a tab that said `shell` and ran the
        # agent it was opened beside.
        inherited = without_session(
            launched_as(tm, claude_pane(tm, source) or source, agent), agent)
    if inherited:
        command = inherited
    else:
        program = args.agent_cmd or agent.command
        if not program:
            die(f"the {agent.name} profile has no command of its own; say "
                f"what to run with --agent-cmd")
        # A command line, not a program name: `--agent-cmd` is how you put
        # something in front of the agent - a sandbox, a container, `env`,
        # `nice` - and quoting the whole string as one word made a filename
        # with spaces in it that could never be run. Split as a shell would,
        # then quoted word by word below, so a path with a space in it still
        # works when you quote it yourself.
        try:
            base = shlex.split(program) or [program]
        except ValueError:
            base = [program]            # unbalanced quotes: take it as given
        if not args.agent_cmd and not args.menus:
            # The agent answers in prose instead of opening a question menu,
            # which a sidebar full of notes has no way to answer.
            base += list(agent.no_menu_args)
        command = " ".join(shell_quote(c) for c in base + extra)

    command = fence_tab(command, project, agent, args,
                        inherited=bool(inherited))

    # An agent picks a conversation id of its own unless told one. Telling it
    # means the tab can be asked for by name after a reboot; anything the
    # user said about sessions wins over that, and an agent whose profile
    # knows no such flag is left to name its own conversation - the tab then
    # gets the `tab-` key below, exactly as a bare --continue does.
    session = getattr(args, "session", "") or session_named(command, agent)
    if (agent.names_sessions and not session
            and not names_a_session(command, agent)):
        session = str(uuid.uuid4())
        command = with_words(command, [agent.session_flag, session], agent)

    # Notes belong to the conversation, not to the directory it runs in, so a
    # new tab starts with an empty sidebar and a resumed one - same id, same
    # directory - finds its notes waiting. A bare --continue is the one tab
    # whose id we cannot know yet: it gets a directory of its own anyway, and
    # the window record below is what leads `resume` back to it.
    unknown = f"tab-{uuid.uuid4().hex[:12]}"
    store_dir = (getattr(args, "store", None)
                 or session_dir(project, session or unknown))
    name = os.path.basename(project.rstrip("/")) or "root"
    env = pane_env(agent)

    # Capture the new pane's id directly: window names are not unique, so
    # looking one up by name can land in the wrong window.
    launch = (prime_rows(command, args.virtual_rows)
              if args.virtual_rows else command)
    make_home(command)                  # before docker makes it, as root
    launched = time.time()              # before the pane, as in `open_tab`
    cols, rows = room_for_new_windows(tm)     # as in `open_tab`
    if not tm.server_running():
        left = tm.run("-f", config, "new-session", "-d", "-s", SESSION_NAME,
                      "-x", str(cols), "-y", str(rows),
                      "-n", name, "-c", project, *env,
                      "-P", "-F", "#{pane_id}", launch).strip()
    else:
        use_client_size(tm)
        left = tm.run("new-window", "-d", "-t", f"{SESSION_NAME}:", "-n", name,
                      "-c", project, *env,
                      "-P", "-F", "#{pane_id}", launch).strip()
    time.sleep(0.4)                     # a refused session dies about now
    if not tm.pane_exists(left):
        # From a key binding there is no terminal to print to, so say it in
        # tmux's own message line instead of failing silently.
        if getattr(args, "client", None):
            tm.ok("display-message", "-c", args.client,
                  f"sticky: {command} exited immediately")
        die(f"the command exited immediately: {command}\n"
            f"       check that it runs on its own, or say what to run "
            f"with --agent-cmd")
    install_hooks(tm)                   # the server exists now, so it can
    window = tm.fmt(left, "#{session_name}:#{window_index}")
    tm.set_option(left, "@sticky_agent_cmd", command)
    # Where this tab's agent keeps what it writes down. Empty on the host,
    # where it is your own home and everybody knows; a directory of ours
    # when the agent is in a container, so the sidebar can read the
    # transcript without knowing that there is one.
    mark_fenced(tm, left, command)
    tm.set_option(left, "@sticky_session", session or unknown)
    tm.set_option(left, "@sticky_agent", agent.name)      # before the sidebar
    # On the window, not the pane: the status line resolves a format
    # against whichever pane is active, and half of a sticky window is
    # the sidebar.
    tm.ok("set-option", "-w", "-t", left, "@sticky_mark", agent.mark)
    count_rows(tm)      # the tab is an agent tab as of now
    mark_launch(tm, left, agent, launched)             # and before it, too
    open_sidebar(tm, binary, left, project, args.sidebar_width, store_dir)
    # A bare --continue leaves the id with the agent, so the tab is remembered
    # under a key of our own and marked as what it is. Without a key nothing
    # is written at all, and the notes taken in it are lost at the next
    # restart along with any way of finding the directory they went to.
    record_window(session or unknown, project=project, command=command,
                  store=store_dir, continued=not session, agent=agent.name,
                  width=args.sidebar_width, virtual_rows=args.virtual_rows,
                  name=name, index=tab_index(tm, left))

    if args.virtual_rows:
        virtual_window(tm, window, args.virtual_rows)

    if args.detach:
        print(left)
        return 0
    return attach(tm, window, getattr(args, "client", None))


def attach(tm: Tmux, window: str | None, client: str | None = None) -> int:
    flag = "-S" if "/" in tm.socket else "-L"
    if client or os.environ.get("TMUX"):
        if window:
            target = ["-c", client] if client else []
            tm.run("switch-client", *target, "-t", window)
        return 0
    if window:
        try:
            tm.run("select-window", "-t", window)
        except RuntimeError:
            pass
    cmd = ["tmux", flag, tm.socket, "attach-session", "-t", SESSION_NAME]
    return subprocess.call(cmd)


# How long a tab has to have been the one you are in before a double click
# on it renames it. Shorter than that, the click is what brought you there.
RENAME_SETTLE = 0.5


def tab_agent_pane(tm: Tmux, window: str) -> tuple[str, str]:
    """The tab's record key and project, read off its agent pane."""
    try:
        rows = tm.run("list-panes", "-t", window, "-F",
                      "#{@sticky_role}\t#{@sticky_session}\t"
                      "#{@sticky_project}").splitlines()
    except RuntimeError:
        return "", ""
    for line in rows:
        role, session, project = ([*line.split("\t"), "", ""])[:3]
        if role == "claude":
            return session, project
    return "", ""


def cmd_rename(args) -> int:
    """Name a tab, and keep the name for when it is reopened.

    `--ask` puts tmux's own prompt up, filled with the name it has now; a
    double click on the status line and `C-g ,` both come here. From a
    click it only asks once the tab has been yours for RENAME_SETTLE
    seconds - otherwise a double click on another tab would switch to it
    and rename it in one breath. What the prompt runs is `rename-window`
    and then this again without `--ask`, which reads the name back off the
    window rather than off a shell line, so no name needs quoting twice.
    Saved in the tab's record, so `resume` brings it back under the name
    you gave it. An empty name puts the project's back.
    """
    tm = Tmux(args.socket)
    window = args.window
    if args.ask:
        if args.settled:
            # The stamp is written by the hook the first click set off,
            # which runs in the background: a moment's grace, so a click
            # that switched tabs is not read before it says so.
            time.sleep(0.15)
            arrived = tm.run("show-options", "-wqv", "-t", window,
                             "@sticky_arrived").strip()
            try:
                if time.time() - float(arrived) < RENAME_SETTLE:
                    return 0
            except ValueError:
                pass                    # never stamped: it has been a while
        name = tm.fmt(window, "#{window_name}")
        again = [self_path(), "rename", "--window", window]
        if args.socket:
            again += ["--socket", args.socket]
        shell = " ".join(shell_quote(word) for word in again)
        quoted = shell.replace("\\", "\\\\").replace('"', '\\"')
        prompt = ["command-prompt", "-I", name, "-p", "tab name:",
                  f'rename-window -t {window} -- "%%" ; '
                  f'run-shell -b "{quoted}"']
        if args.client:
            prompt[1:1] = ["-t", args.client]
        tm.ok(*prompt)
        return 0

    session, project = tab_agent_pane(tm, window)
    name = tm.fmt(window, "#{window_name}").strip()
    if not name:
        name = os.path.basename(project.rstrip("/")) or "?"
        tm.ok("rename-window", "-t", window, "--", name)
    if session:
        record_window(session, touch=False, name=name)
    return 0


def cmd_fit(args) -> int:
    """Put the sidebars and the viewport back; run from tmux's hooks."""
    tm = Tmux(args.socket)
    if getattr(args, "wake", ""):
        # When this tab was arrived at, first of everything: a double click
        # on a tab you are not in is a click that switches and a click that
        # renames, a few milliseconds apart, and `rename --ask` tells the
        # two apart by this stamp alone.
        tm.ok("set-option", "-w", "-t", args.wake, "@sticky_arrived",
              f"{time.time():.3f}")
    try:
        listing = tm.run("list-panes", "-a", "-F",
                         "#{pane_id}\t#{@sticky_role}\t#{@sticky_width}\t"
                         "#{window_zoomed_flag}\t#{pane_pid}\t#{pane_width}\t"
                         "#{@sticky_log}\t#{window_id}\t#{window_active}")
    except RuntimeError:
        return 0
    started = time.monotonic()
    # Read out of the listing that was being taken anyway, so a log nobody
    # turned on costs nothing. `fit` is what a tab switch reaches first, so
    # it is where the timeline of one begins.
    logging = ""
    woken = []
    # Arriving at a tab changes that tab's geometry and nobody else's, so
    # only its sidebar has anything to look at again. Waking all nine put
    # nine processes and their two dozen tmux calls through a single-threaded
    # server at the same instant, which is most of the third of a second
    # between the click and the last sidebar drawing.
    #
    # A resize with no tab named wakes the tabs on screen and no others: a
    # tab in the background draws nothing anyone sees, and is woken by
    # arriving at it like any other. Waking all of them is what a move to a
    # bigger monitor - or a laptop waking up - cost all at once.
    only = getattr(args, "wake", "") or ""
    for line in listing.splitlines():
        parts = [*line.split("\t"), "", "", "", "", "", "", "", "", ""][:9]
        logging = logging or parts[6].strip()
        if parts[1] != "sidebar":
            continue
        if (parts[7].strip() == only if only
                else parts[8].strip() == "1"):
            woken.append(parts[4])
        if parts[3] == "1":
            continue
        try:
            width = int(parts[2])
        except ValueError:
            continue
        if parts[5] == str(width):
            continue          # already that wide: this runs on every switch
        tm.ok("resize-pane", "-t", parts[0], "-x", str(width))
    if logging:
        log_line(logging, f"fit: began, {len(woken)} sidebar(s) to wake"
                          f"{' (this tab only)' if only else ''}")
    fit_windows(tm)
    use_client_size(tm)     # a tab opened later is opened at this size
    pin_clients(tm)
    # The hooks that call this are the ones that change how much room the
    # sidebar has. Nothing else would tell it, and it no longer looks.
    for pid in woken:
        if pid.isdigit():
            try:
                os.kill(int(pid), signal.SIGUSR1)
            except OSError:
                pass
    if logging:
        log_line(logging,
                 f"fit: done in {1000 * (time.monotonic() - started):.0f}ms")
    return 0


def cmd_attach(args) -> int:
    tm = Tmux(args.socket)
    if not tm.server_running():
        die("no sticky session; run: sticky-chat start")
    return attach(tm, None)
