"""The pane on the right: what it draws, and its key handling."""

from __future__ import annotations

import difflib
import os
import select
import signal
import subprocess
import sys
import time

from .agents import CLAUDE, Agent, discover_session, limit_notice
from .placement import VIEW_FORMAT, pane_view, parse_view, resolve
from .sandbox import requests_for
from .store import (
    agent_of,
    conversations_open,
    open_store,
    record_window,
    resolve_project,
)
from .tmux import Tmux
from .util import (
    BOLD,
    CLOCK_HIT,
    COL_COMMITTED,
    COL_FOOTER,
    COL_PENDING,
    DIM,
    RESET,
    RESET_ROWS,
    REVERSE,
    STATUS_COLOR,
    STRIKE,
    die,
    log_line,
    read_key,
    reset_notice,
    self_path,
    shell_quote,
    terminal_size,
    truncate,
    visible,
    when_to_send,
    without_animation,
    wrap,
)

                            # Claude repaints the bottom of its frame in place,
                            # and a frame taller than the screen eats the
                            # scrollback above it; 200 is more than any one
                            # frame and still a trivial grid for tmux to carry
SIDEBAR_IDLE = 30.0         # not a heartbeat: the seatbelt on a missed wake


SIDEBAR_TICK = 0.5          # the fallback where tmux cannot say "look again"


SIDEBAR_BUSY = 0.5          # while output keeps coming, work this often at most


SIDEBAR_AWAY = 2.0          # ... and in a tab in the background: it only has
                            # to notice the agent stopping, not keep up with it



SIDEBAR_FROZEN_TICK = 2.0   # while you are scrolled back through the history


SIDEBAR_SETTLE = 0.3        # one more pass after output or a scroll settles


# The keys the sidebar answers to itself. Everything else printable belongs
# to the agent: see `typing_through`.
# The digits are deliberately *not* here: in the sidebar a letter it has no
# use for is forwarded to the agent, so you can start typing at the pane your
# eye was on - and a digit that was intercepted instead handed the whole
# pending batch to another tab, silently, with no way back. Typing a message
# with a `2` in it while the sidebar had focus sent four notes into another
# conversation. `C-g 1`-`9` does it now, in the sidebar only: see the
# bindings in `config.py`.
SIDEBAR_KEYS = frozenset(
    "qrhgG?><\t\r\n xFuSst\x19\x05")


# Looking for the id an agent chose for itself: how often, and for how much
# of the tab's life. Both are generous rather than tight - one glob and one
# short read, a handful of times - and the window is bounded because an agent
# that never writes a transcript is a normal outcome, not something to keep
# waiting for. Once the id is found or given up on, `hunting` is False and
# this costs one comparison a pass.
DISCOVER_EVERY = 5.0

DISCOVER_WINDOW = 60.0


# How long an agent has to stay quiet before its tab is called done. Every
# agent prints in bursts and pauses inside a turn - reading a file, running
# a command - so this is longer than any of those and shorter than anyone's
# patience. It is the only definition of "finished" that works for all of
# them: a bell is a thing an agent may or may not choose to ring.
DONE_QUIET = 2.5


# An agent that has run out of turns says so and stops. Sticky can put the
# asking back on a clock: wait until the limit resets, plus a few minutes
# because a reset time is when it starts working and not a moment before,
# then send one word. Three times and no more - if three attempts have not
# got past it, something is wrong that waiting will not fix, and an agent
# left poking a wall all night is worse than one that stopped.
CONTINUE_GRACE = 240.0

CONTINUE_TRIES = 3

CONTINUE_WORD = "continue"


# An agent that stops because it thinks it is finished is the other half of
# the same wish. The clock above waits out a limit nobody chose; this is a
# standing instruction, given in advance, to say the same word when a turn
# ends of its own accord - `C-g a` for five more, `C-g A` for as long as it
# takes. Five because that is a coffee's worth of work rather than a number
# anybody has to think about, and it stacks, so twice is ten.
AUTO_STEP = 5

# What `C-g A` writes down instead of a count.
AUTO_FOREVER = -1

# How long a turn has to keep printing before the poke that started it counts
# as having achieved something. A turn that did any work at all prints for
# seconds; one that only echoed the word back prints for a fifth of one. This
# is the rail that stops an arm - `C-g A` especially - from typing `continue`
# at an agent that has exited to a shell, every three seconds, all night. An
# agent that genuinely finishes in under a second had nothing left to do, so
# standing the arm down there is the right answer by accident as well.
AUTO_WORKED = 1.0


# What the agents draw their input box between: a rule above and a rule
# below, Claude and Codex alike.
RULE_CHARS = frozenset("\u2500\u2501\u2550\u256d\u256e\u2570\u256f")
SEND_TRIES = 2               # how often a swallowed Enter is pressed again
# How often a fenced tab looks for a request its agent has left.
ASK_EVERY = 2.0


def input_box(lines: list[str]) -> list[str]:
    """The rows between the last two rules on the screen: the input box.

    Empty when there are not two, which is a screen this cannot read - and
    so one where nothing is pressed again.
    """
    rules = [i for i, line in enumerate(lines)
             if len(line.strip()) >= 10
             and set(line.strip()) <= RULE_CHARS]
    if len(rules) < 2:
        return []
    return lines[rules[-2] + 1:rules[-1]]


def still_typed(lines: list[str], text: str) -> bool:
    """Whether `text` is still sitting in the input box, not yet sent.

    Compared without whitespace, because the box wraps and indents what it
    holds, and by the end of the text, which is what a box too small for
    all of it shows. A paste folded into a placeholder counts as there.
    """
    box = "".join("".join(line.split()) for line in input_box(lines))
    if not box:
        return False
    if "[Pasted" in box:
        return True
    tail = "".join(text.split())[-20:]
    return bool(tail) and tail in box


def press_enter(tm: Tmux, pane: str, text: str) -> bool:
    """Press Enter to send `text`, and again if it is still in the box.

    Codex takes characters that arrive fast as a paste, and an Enter right
    after a paste as one more line of it - so over a slow link the Enter
    that should have sent the notes became a newline under them, and even
    an Enter pressed by hand did nothing until a key had been typed first.
    That is what this does when the text has not gone: type a space, take
    it back, and press Enter again.
    """
    tm.ok("send-keys", "-t", pane, "Enter")
    for _ in range(SEND_TRIES):
        time.sleep(0.5)
        try:
            height = int(tm.fmt(pane, "#{pane_height}") or 0)
            lines = tm.capture(pane, 0, height - 1)
        except (RuntimeError, ValueError):
            return True
        if not still_typed(lines, text):
            return True
        tm.ok("send-keys", "-t", pane, "Space")
        time.sleep(0.15)
        tm.ok("send-keys", "-t", pane, "BSpace")
        time.sleep(0.15)
        tm.ok("send-keys", "-t", pane, "Enter")
    return False


def say_to(tm: Tmux, pane: str, word: str) -> None:
    """Type one word at the agent and press Enter.

    Typed rather than pasted: one word needs no buffer, and an agent that
    folds a paste into a placeholder would fold this too. Copy mode is left
    first, because somebody scrolled back through the output has a pane
    where every letter is a motion - which would turn `continue` into eight
    of them and send nothing.
    """
    tm.ok("send-keys", "-X", "-t", pane, "cancel")
    tm.ok("send-keys", "-t", pane, "-l", word)
    time.sleep(0.15)                    # let the agent take the word in
    press_enter(tm, pane, word)


# How long a restarted agent gets to put its input box up before a line
# meant for it is given up on, and how long the box is left to settle.
PREFILL_WAIT = 120.0
PREFILL_SETTLE = 1.5


def prefill(tm: Tmux, pane: str, text: str,
            wait: float = PREFILL_WAIT) -> bool:
    """Put `text` in the agent's input box and leave it there, unsent.

    For what the agent should hear next and you should get to read first:
    after a request is answered, which paths it now has and which it does
    not. Typed, not sent - it is your message to send, edit or delete.

    Waits for the box, because the usual moment for this is just after a
    restart, when the pane is still a container starting and a conversation
    being replayed. Keys sent before the box is there go to whatever is -
    which at that moment is nothing that should have them. False if the box
    never came.
    """
    until = time.monotonic() + wait
    while True:
        try:
            height = int(tm.fmt(pane, "#{pane_height}") or 0)
            lines = tm.capture(pane, 0, height - 1)
        except (RuntimeError, ValueError):
            return False
        if len([line for line in lines if len(line.strip()) >= 10
                and set(line.strip()) <= RULE_CHARS]) >= 2:
            break                       # a rule above and a rule below
        if time.monotonic() >= until:
            return False
        time.sleep(0.5)
    time.sleep(PREFILL_SETTLE if wait else 0)
    tm.ok("send-keys", "-X", "-t", pane, "cancel")
    tm.ok("send-keys", "-t", pane, "-l", " ".join(text.split()))
    return True


def carry_on(tm: Tmux, pane: str, left: int, screen: str,
             before: str, worked: bool = True) -> tuple[int, str, str]:
    """Say the word at an agent that has stopped, if it was asked for.

    Comes back as what is left of the arm, the screen to compare the next
    stop against, and anything worth saying in the log.

    The two rails are the whole reason this is not three lines, because the
    thing to be afraid of is an arm that cannot tell work from nothing and
    types `continue` at an agent which has exited to a shell, every few
    seconds, for as long as the count allows - which for `C-g A` is for
    ever. One rail is the screen: an agent whose window redraws to exactly
    what it was did nothing with the word. The other is the clock, because
    an agent that only echoes the word back has a screen that *has* changed
    - by the width of the word - and the thing that gives it away is that it
    stopped printing a fifth of a second later. Either answer spends the arm
    rather than the night.
    """
    if before and (screen == before or not worked):
        # Off the pane and not only out of this function. The count on the
        # pane is what the next pass reads, so a stand-down that forgot it
        # would be read back as a live arm a second later - which is how an
        # arm that had given up carried on anyway.
        tm.ok("set-option", "-p", "-u", "-t", pane, "@sticky_autocontinue")
        return 0, "", "carrying on achieved nothing: stood down"
    say_to(tm, pane, CONTINUE_WORD)
    left = left if left == AUTO_FOREVER else left - 1
    if left:
        tm.ok("set-option", "-p", "-t", pane, "@sticky_autocontinue",
              str(left))
    else:
        tm.ok("set-option", "-p", "-u", "-t", pane, "@sticky_autocontinue")
    said = "without end" if left == AUTO_FOREVER else f"{left} left"
    return left, screen, f"carried on, {said}"


# How much of a diff is worth keeping when the log is on. A whole screen
# would be most of the answer buried in all of the question.
LOG_ROWS = 40


def to_log(path: str, pane: str, size: str, what: str,
           before: list[str] | None = None,
           after: list[str] | None = None) -> None:
    """Append what the sidebar just decided, and the rows behind it.

    Off unless `@sticky_log` names a file, and read out of the per-pass
    query that runs anyway, so it can be turned on while everything is
    running and costs nothing at all while it is off. A tab that marks
    itself unread when nothing happened is the thing this is for: the
    answer is always "what changed on screen", and that is not a question
    anybody can answer afterwards from a pane that has since moved on.
    """
    if not log_line(path, f"{pane} {size} {what}"):
        return
    try:
        with open(path, "a") as fh:
            if before is None or after is None:
                return
            shown = 0
            for line in difflib.unified_diff(before, after, lineterm="", n=0):
                if line.startswith(("---", "+++")):
                    continue
                if shown >= LOG_ROWS:
                    fh.write("    ... and more\n")
                    break
                fh.write(f"    {line}\n")
                shown += 1
    except OSError:
        pass                            # a log nobody can write is not a fault


# ------------------------------------------------------------------ drawing


BAND_SHARE = 30          # percent of the sidebar given to the list of notes above


CLOSE = "[x]"            # strikes the note out; brackets so it reads as a button


def close_column(width: int) -> int:
    """The button's first cell - and the first cell a click on it lands in.

    Pinned to the right edge rather than trailing the text, so every note
    offers the same target and the drawn button is the one the mouse finds.
    """
    return max(0, width - len(CLOSE))


def with_close(line: str, width: int, lit: bool = False) -> str:
    """Pad a rendered line out and hang the button off its right edge.

    Dim at rest: a column of twenty buttons should not shout. `lit` is the
    cursor sitting on the note, which is also the note the `x` key would
    strike out - so the key and the button light up as the same thing.
    """
    pad = max(1, close_column(width) - visible(line))
    return f"{line}{' ' * pad}{BOLD if lit else DIM}{CLOSE}{RESET}"


# ------------------------------------------------------------------- help


def help_sections(agent: Agent = CLAUDE) -> list[tuple[str, list[str]]]:
    """The help panel's text, with the agent named where it is named.

    Only three lines out of the page know which agent is in the pane, and
    they read wrongly rather than harmlessly when it is another one: nothing
    is sent "to Claude" from a Gemini tab, and /exit is not everyone's word
    for leaving. The rest is sticky's own keys and says nothing about it.
    """
    return [
        ("Add a note", [
            "Mouse: select output, type, Enter",
            "Keys: C-g [ scroll \u00b7 v select \u00b7 N",
        ]),
        ("Shortcuts (this pane)", [
            "s send \u00b7 S send now \u00b7 u unmark",
            "r reload \u00b7 q close \u00b7 ? this page",
            "Selecting copies \u00b7 y copies again",
            "Click \u2018sticky\u2019 to cross panes",
        ]),
        (f"Send to {agent.short}", [
            "C-g s pastes the pending notes",
            "C-g S pastes and sends",
            "C-s while typing sends too,",
            "  alt-enter sends and enters",
            "C-g u unmarks the last batch",
            "C-g 1-9 sends to that tab",
            "t sends later: it asks when",
            "Click the clock row to call it",
            "  off, and again to put it back",
        ]),
        ("Keyboard", [
            "Arrows/kj pick \u00b7 PgUp/Dn faster",
            "Enter edits \u00b7 space finds it",
            "x strikes out \u00b7 esc lets go",
            "Tab or > < change tab",
            "Any other letter types in chat",
        ]),
        ("Tabs", [
            "C-g c new: it asks which agent",
            "C-g n next \u00b7 C-g w list",
            "C-g C new, tall window",
            "C-g o reopens a closed tab",
            "C-g , or double-click it renames",
            "C-g F forks chat and notes",
            "C-g B box · C-g b unbox",
            "C-g j lists what it is running",
            "C-g k stops what it is running",
            f"C-g a {AUTO_STEP} more turns · C-g A",
            f"  for all of them, until {agent.short}",
            "  is told otherwise (A again)",
        ]),
        ("Leaving", [
            f"C-g d detach \u2014 {agent.short} runs on",
            "C-g Q closes all",
            "sticky-chat resume brings back",
            agent.exit_hint,
        ]),
        ("Development", [
            "C-g r reloads config + pane",
        ]),
    ]


HELP_SECTIONS = help_sections()        # the default profile's, for callers


# ------------------------------------------------------------------- help


# How often the reason for a standing clock is looked for again.
REASON_EVERY = 30.0


def still_limited(agent: Agent, project: str, session: str, screen: str,
                  saw: str, home: str = "") -> bool:
    """Whether what a clock was set for is still true.

    An agent that keeps a record is asked again: the newest notice must
    still say it has stopped, and must not say the limit has lifted or that
    the agent is carrying on by itself. One that keeps no record is asked of
    the screen - the row that armed the clock has to still be on it. With
    nothing remembered about why it was armed, the answer is yes: a clock
    nobody can explain is not one to throw away on a guess.
    """
    if agent.notice_path:
        told, itself = limit_notice(agent, project, session, home)
        return bool(told) and not itself
    return not saw or saw in screen


def arms_itself(tm: Tmux) -> bool:
    """Whether a tab may set its own clock when an agent runs out of turns.

    On unless `@sticky_continue` says otherwise, and read at the moment a
    tab would arm rather than held in hand, so turning it off takes hold
    without a reload. Asked once per notice, which is rarely.
    """
    try:
        said = tm.run("show-options", "-gqv", "@sticky_continue").strip()
    except RuntimeError:
        return True
    return said.lower() not in ("off", "0", "no", "false")


def typing_through(key: str) -> bool:
    """Whether this keystroke was meant for the agent rather than for here.

    The sidebar's own keys are few and the rest of the keyboard is how you
    talk to the agent, so a letter it has no use for is not an error to
    swallow - it is the first letter of a sentence, typed at the pane the
    eye was on. It crosses to the chat and arrives there, which is what
    pressing it meant. The same bargain the transcript makes when you type
    while scrolled back, where an ordinary key leaves copy mode and lands
    in the prompt rather than being read as a motion.

    Only printable characters: the arrows, the page keys and the wheel are
    how you move about in here, and a control code is nobody's sentence.
    """
    return len(key) == 1 and key.isprintable() and key not in SIDEBAR_KEYS


def footer_text(placed: list[dict], listed: int = 0, due: float = 0.0,
                saying: str = "", auto: int = 0) -> str:
    """The bottom line: what is pending, and what is off screen either way.

    How much Claude has printed while you read is *not* here - it is on the
    status line, at the bottom of the window you are looking at rather than
    at the foot of the pane beside it, and it costs no room there.
    """
    pending = sum(1 for p in placed if p["note"]["status"] == "pending"
                  and not p["note"].get("deleted"))
    parts = [f"{pending} pending"]
    if due:
        # The one thing here that is about the future rather than the
        # screen, and worth the room: a batch waiting on a clock is easy to
        # forget having set. A clock rather than an arrow when it is the
        # agent being restarted rather than notes being sent.
        #
        # `at`, because without it this is two digits, a colon and two more
        # digits next to an hourglass, which is the shape of a stopwatch:
        # read as how long the tab has been idle rather than when something
        # is going to happen to it.
        sign = "\u29d7" if saying else "\u21b3"      # a clock, or an arrow
        parts.append(f"{sign} at "
                     f"{time.strftime('%H:%M', time.localtime(due))}")
    if auto:
        # Short, because this row is abbreviations - and here at all because
        # a tab that will start the next turn by itself is a fact about the
        # tab, not an event, so there is no moment at which to announce it.
        parts.append("\u21ba\u221e" if auto == AUTO_FOREVER
                     else f"\u21ba{auto}")
    if listed:
        parts.append(f"\u2191{listed} above")
    if any(p["note"]["status"] == "committed" for p in placed):
        parts.append("u unmark")
    parts.append("? help")
    return "  ".join(parts)


def how_long(seconds: float) -> str:
    """A wait, the way somebody waiting would say it.

    Rounded up rather than down: a clock that says one minute and fires in
    ninety seconds has told the truth late, and the number here is read by
    somebody deciding whether to wait for it or go to bed.
    """
    minutes = max(0, int(seconds + 59) // 60)
    if minutes < 1:
        return "in under a minute"
    if minutes < 60:
        return f"in {minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"in {hours}h" if not minutes else f"in {hours}h {minutes}m"


def ask_line(waiting: list[dict]) -> str:
    """The prominent row for a fenced agent that has asked for a path.

    It takes the row a clock or an arm would have, and comes first, because
    it is the one of the three that is waiting on you: the agent has stopped
    and said so, and nothing else in this tab will move until it is
    answered. The key leads, since the row is as wide as the sidebar and the
    path is what can afford to be cut short.
    """
    if not waiting:
        return ""
    items = [item for request in waiting for item in request["items"]]
    net = [item for request in waiting for item in request.get("net", [])]
    if len(items) == 1 and not net:
        path, write = items[0]
        return f"C-g G: allow {'writing' if write else 'reading'} {path}?"
    if len(net) == 1 and not items:
        kind, target, write = net[0]
        return (f"C-g G: allow reaching {target}?" if kind == "host" else
                f"C-g G: allow {'pushing to' if write else 'fetching'} "
                f"{target}?")
    if not net:
        return f"C-g G: the agent asks for {len(items)} paths"
    return f"C-g G: the agent asks for {len(items) + len(net)} things"


def auto_line(auto: int) -> str:
    """The prominent half of an arm: that this tab will not stop.

    Where a clock has `due_line`, an arm has this. It earns the row for the
    same reason: the one thing in here that should never come as a surprise
    is a tab starting a turn while nobody is looking, and an arm does that
    every time the agent thinks it has finished.
    """
    if not auto:
        return ""
    if auto == AUTO_FOREVER:
        return "\u21ba carrying on, until you say otherwise"
    return f"\u21ba carrying on, {auto} more {'time' if auto == 1 else 'times'}"


def due_line(due: float, saying: str, pending: int,
             struck: bool = False) -> str:
    """The prominent half of a clock: what is going, and how long until it.

    The footer has the hour, which is the part worth having at four in the
    morning; this is the part worth having now. Kept as its own row because
    a tab sending something on its own while nobody is looking is the one
    thing in here that should never come as a surprise - and because the
    footer is a row of abbreviations, which is the wrong register for it.
    """
    if not due:
        return ""
    left = how_long(due - time.time())
    if saying:
        said = f"\u29d7 sending \u201c{saying}\u201d {left}"
    else:
        notes = "note" if pending == 1 else "notes"
        said = f"\u21b3 sending {pending} {notes} {left}"
    if not struck:
        return said
    # Struck out rather than gone: what it was going to do and when is what
    # you want in front of you while deciding whether to let it, and a row
    # that vanishes when clicked leaves nothing to click a second time.
    return f"{STRIKE}{said}{RESET}{COL_FOOTER} off"


def build_help(width: int, height: int,
               agent: Agent = CLAUDE) -> list[str]:
    """The sidebar's welcome panel: shown until the first note exists."""
    body_h = max(1, height - 1)
    text_w = max(8, width - 1)         # one column of indent, one column spent
    hint = f"{BOLD} press any key to go back{RESET}"
    room = max(1, body_h - 2)

    def render(spaced: bool) -> list[str]:
        lines = [f"{BOLD} sticky-chat{RESET}",
                 f"{DIM} notes for {agent.label}{RESET}"]
        for title, paragraphs in help_sections(agent):
            if spaced:
                lines.append("")
            lines.append(f"{COL_PENDING} {truncate(title, text_w)}{RESET}")
            for para in paragraphs:
                for line in wrap(para, text_w, 6):
                    lines.append(f"{DIM} {line}{RESET}")
        return lines

    # Losing the gaps between sections beats losing a section off the bottom.
    out = render(True)
    if len(out) > room:
        out = render(False)
    if len(out) > room:
        out = out[:room]
    return out + [""] * (room - len(out)) + ["", hint][:body_h - room]


def history_order(placed: list[dict]) -> list[dict]:
    """Every note in the order the sidebar lists them, oldest first.

    By the row its text is on, which is what "oldest" means on a screen -
    but only for the notes whose row is a row in *this* pane. `abs_line`
    counts from the top of one pane's scrollback and says nothing about
    another's, and a tab that has been resumed or reopened is full of notes
    carrying numbers from panes that are gone. Those numbers are large - the
    pane they were counted in had been running all day - so sorted in with
    the rest they crowd out everything taken since, and the band, which
    shows the newest end of this list, showed yesterday instead of the note
    just taken.

    So they go above everything placed here, and among themselves by the
    pane they were taken in and then by their row in it. Within one pane
    that row is exact, which matters because when a note was taken is only
    nearly the same as where it sits: going back to annotate something
    further up makes a later note that belongs earlier, and its row says so
    while its clock does not. Across panes there is nothing to compare but
    the clock, so the panes themselves are ordered by when each began.
    """
    began: dict[str, str] = {}
    for item in placed:
        if item.get("here", True):
            continue
        note = item["note"]
        pane, when = note.get("pane", ""), note.get("created", "")
        if when and when < began.get(pane, "\uffff"):
            began[pane] = when

    def where(item: dict) -> tuple:
        note = item["note"]
        if item.get("here", True):
            return (1, "", note.get("abs_line", 0))
        pane = note.get("pane", "")
        if not pane:
            # Older notes than the day sticky began writing down which pane
            # it measured them in. The row they carry belongs to a pane
            # nobody can name, so it is not a position and sorting by it
            # shuffles panes together. When they were taken is all they
            # have, and all they need: they go where their clock says.
            return (0, note.get("created", ""), 0)
        return (0, began.get(pane, ""), note.get("abs_line", 0))

    return sorted(placed, key=where)


def band_window(placed: list[dict], band_h: int, scroll: int,
                top: int = 0, room: int = 0) -> tuple[list[dict],
                                                      list[dict], int, int]:
    """Split the notes into the band's list and the row-aligned ones.

    A note is drawn on its own row when you can see the line it is about.
    Everything else is in the band, which lists what is above what you can
    see: notes that scrolled off the top, notes whose text is further down
    the pane than the screen reaches, notes above the viewport when the
    window is taller than the terminal, notes sitting under the band itself,
    and notes whose row means nothing here at all because they were taken
    before a resume. Scrolling the band walks back through every note ever
    taken, so the whole history is reachable without touching the agent's
    pane.

    One list, because two were not worth what they cost. `room` is how many
    rows the aligned map really has: a note past the end of it has nowhere
    to be drawn, so it belongs in the band like any other note you cannot
    see - and saying so here is what replaced a band at the foot, a rule for
    guessing which side of the screen an unplaceable note was on, and a
    circular sizing pass between the two.
    """
    listed, aligned = [], []
    for item in placed:
        row = item["row"]
        # No row at all, a row the band itself is sitting on, or a row past
        # the end of the map: three ways of not being drawable beside the
        # line it is about, and one list for all of them.
        if row is None or row < top + band_h or (room and row >= room):
            listed.append(item)
        else:
            aligned.append(item)

    history = history_order(placed)
    # Where the band ends: after the last note that belongs in it, found in
    # the order rather than counted off the front of it. Counting assumed
    # every listed note sorts before every aligned one, which is true only
    # while their rows are counted from the same place - and they are not on
    # an alternate screen, where the pane has no scrollback and everything
    # placed on it is numbered from nearly zero while the notes above it
    # still carry the numbers the normal buffer gave them. A note past the
    # count was then in no window at any scroll position: not on a row, not
    # in the band, reachable nowhere.
    #
    # With nothing above the view there is nothing to preview: the band only
    # earns its rows once you scroll it back through the whole history.
    seats = {item["id"] for item in listed}
    last = max((at for at, item in enumerate(history) if item["id"] in seats),
               default=-1)
    anchor = (last + 1) or (len(history) if scroll else 0)
    # The rule always costs a row; the "N more" line costs another, but only
    # when there is something for it to say. Reserving it either way would
    # put the oldest note permanently out of the cursor's reach.
    capacity = max(1, band_h - 1)
    if anchor > capacity or scroll:
        capacity = max(1, band_h - 2)
    # Scrolling only makes sense while there are older notes left to reveal.
    scroll = max(0, min(scroll, max(0, anchor - capacity)))
    # No floor of one here: with nothing above the view, forcing an entry
    # into the window would list a note the aligned map is already drawing on
    # its own row - the same note twice, each with its own button.
    stop = max(0, anchor - scroll)
    window = history[max(0, stop - capacity):stop]
    return window, aligned, scroll, len(listed)


def note_bullet(note: dict) -> str:
    if note.get("deleted"):
        return "x"
    return "\u2713" if note["status"] == "committed" else "-"


def note_style(note: dict, match: str = "exact") -> str:
    if note.get("deleted"):
        # Dim as well as struck out. A terminal that cannot draw SGR 9
        # drops it without a word, and a note that only went grey reads
        # as committed; faint is the one attribute they all have.
        return COL_COMMITTED + DIM + STRIKE
    return STATUS_COLOR.get((note["status"], match), COL_PENDING)


def band_lines(window: list[dict], hidden: int, width: int, band_h: int,
               scroll: int, hits: list | None = None,
               top: int = 0, cursor: str | None = None) -> list[str]:
    """The dense list, newest at the bottom, over a rule.

    The only thing at the very top is how many older notes did not fit; the
    running count of what is above the screen lives in the footer, at the
    bottom of the pane.
    """
    text_w = max(4, width - 2)
    out: list[str] = []
    if hidden or scroll:
        head = f"\u2191 {hidden} more"
        if scroll:
            head += "   esc"
        out.append(f"{COL_FOOTER} {truncate(head, text_w)}{RESET}")
    room = max(4, close_column(width) - 4)      # " - ", the text, then a gap
    for item in window:
        note = item["note"]
        text = note["note"].strip() or "(no text)"
        mark = REVERSE if item["id"] == cursor else ""
        out.append(with_close(f"{note_style(note)}{mark} {note_bullet(note)} "
                              f"{truncate(text, room)}{RESET}", width,
                              item["id"] == cursor))
        if hits is not None:
            hits.append({"row": top + len(out) - 1, "id": item["id"],
                         "x": close_column(width), "onscreen": False})
    while len(out) < band_h - 1:
        out.append("")
    out = out[:band_h - 1]
    rule = "\u2500" * width
    out.append(f"{DIM}{rule}{RESET}")
    return out


def build_frame(placed: list[dict], width: int, height: int,
                scroll: int = 0, hits: list | None = None,
                top: int = 0, hint: str | None = None,
                cursor: str | None = None, due: float = 0.0,
                saying: str = "", struck: bool = False,
                auto: int = 0, asking: str = "") -> list[str]:
    """One rendered line per sidebar row, aligned with the Claude pane.

    A note keeps the row its text is on, so the aligned part is drawn in
    pane coordinates whatever the terminal shows. `top` is the first row the
    terminal does show - the pan offset, zero unless the window is taller
    than the client - and the band and its sizing follow it, so the list of
    what is above stays at the top of the *screen*.
    """
    pending = sum(1 for p in placed if p["note"]["status"] == "pending"
                  and not p["note"].get("deleted"))
    # A clock first where there is one: it has a time in it, and the arm it
    # would hide is still on the footer.
    coming = (asking or due_line(due, saying, pending, struck)
              or auto_line(auto))
    body_h = max(1, height - (2 if hint else 1) - (1 if coming else 0))
    text_w = width - 2
    top = max(0, min(top, body_h - 1))
    view_h = body_h - top

    band_h = max(3, view_h * BAND_SHARE // 100) if view_h >= 10 else 0
    window, aligned, scroll, listed = band_window(
        placed, band_h, scroll, top, body_h)
    if band_h:
        # Shrink to what the list actually needs; every row saved is a row
        # the aligned map gets back. Never below what holds every entry.
        wanted = listed + 1 + (1 if scroll else 0)
        if wanted < band_h:
            band_h = max(2, wanted)
            window, aligned, scroll, listed = band_window(
                placed, band_h, scroll, top, body_h)
    if band_h and not window and not scroll:
        band_h = 0                      # nothing above: give the rows back
        window, aligned, scroll, listed = band_window(
            placed, 0, 0, top, body_h)

    # Every row of the body is the map's: there is no band at the foot to
    # take any, and a note the map has no row for is in the band above.
    map_h = body_h
    grid: list[str] = [""] * body_h
    claimed = [False] * body_h
    if band_h:
        hidden = max(0, listed - len(window))
        for index, line in enumerate(
                band_lines(window, hidden, width, band_h, scroll, hits,
                           top, cursor)):
            grid[top + index] = line
            claimed[top + index] = True

    # Notes that landed on the same row are drawn as one block: the same
    # line marked twice is one quote with two things to say about it, and
    # the alternative is what used to happen - the second note written over
    # the first, which then existed only in the pending count.
    onscreen = sorted(aligned, key=lambda p: p["row"])
    groups: list[list[dict]] = []
    for item in onscreen:
        if groups and groups[-1][0]["row"] == item["row"]:
            groups[-1].append(item)
        else:
            groups.append([item])

    for index, group in enumerate(groups):
        item = group[0]
        note = item["note"]
        row = item["row"]
        span = min(len(note["rows"]), map_h - row)
        colour = note_style(note, item["match"])

        for offset in range(span):
            line = row + offset
            if line >= map_h:
                break
            if span == 1:
                glyph = "\u258c"
            elif offset == 0:
                glyph = "\u250c"
            elif offset == span - 1:
                glyph = "\u2514"
            else:
                glyph = "\u2502"
            grid[line] = f"{colour}{glyph}{RESET}"
            claimed[line] = True

        limit = map_h - row
        if index + 1 < len(groups):
            limit = min(limit, max(1, groups[index + 1][0]["row"] - row))

        # Each drawn row, and which note it belongs to. A row that starts a
        # note is the one that carries that note's button; the quote above
        # them belongs to the first, which is who a click on it reaches.
        lines: list[tuple[str, dict, bool]] = []
        # Only the note's first row carries the button, and only that row has
        # to leave it the cells; the rows under it get the full width back.
        head_room = max(4, close_column(width) - 3)
        shared = len(group) > 1
        if limit > 1:
            snippet = note["quote"].split("\n")[0].strip()
            if snippet:
                lines.append((f"{DIM}{truncate(snippet, head_room)}{RESET}",
                              item, False))
        for owner in group:
            remaining = limit - len(lines)
            if remaining <= 0:
                break
            said = owner["note"]
            tint = note_style(said, owner["match"])
            bullet = note_bullet(said) + " "
            # With no quote above it, or with the row above belonging to
            # another note, the button shares this row - so the text wraps
            # that much narrower to leave it the cells.
            room = (head_room - len(bullet) if shared or not lines
                    else text_w - 4)
            # "- " marks the note text, so it reads the same here as it does
            # in the block that gets pasted back to Claude.
            chunks = wrap(said["note"] or "(no text)", room, remaining)
            mark = REVERSE if owner["id"] == cursor else ""
            for position, chunk in enumerate(chunks):
                prefix = bullet if position == 0 else "  "
                lines.append((f"{tint}{mark}{prefix}{chunk}{RESET}",
                              owner, position == 0))

        for offset, (rendered, owner, starts) in enumerate(lines):
            line = row + offset
            if line >= map_h:
                break
            prefix = grid[line] if claimed[line] else " "
            rendered = f"{prefix} {rendered}"
            button = starts if shared else offset == 0
            if button:                               # click here to strike
                rendered = with_close(rendered, width,
                                      owner["id"] == cursor)
            grid[line] = rendered
            claimed[line] = True
            if hits is not None:
                # Every row the note is written on is a way into it, the way
                # an entry in either band is: the quote and the answer to it
                # are one note, and it reads as one block. Only the row that
                # starts a note carries the button, so only that row can
                # strike it out - an x column past the width is one the
                # mouse never reaches.
                hits.append({"row": line, "id": owner["id"], "onscreen": True,
                             "x": close_column(width) if button
                             else 10 ** 6})

    frame = [line if line else "" for line in grid]
    if coming:
        if hits is not None:
            # Not a note, so it carries an id no note can have. The whole
            # row is the button: there is one thing on it and one thing it
            # does, and a target the width of the pane is easier to hit
            # than a bracket at the end of it.
            hits.append({"row": len(frame), "id": CLOCK_HIT,
                         "x": 0, "onscreen": True})
        frame.append(f"{COL_PENDING}{truncate(coming, width)}{RESET}")
    if hint:
        frame.append(f"{COL_FOOTER}{truncate(hint, width)}{RESET}")
    # What the band below actually holds, which is not what `placed` says:
    # a note whose row the band took is listed there too.
    frame.append(f"{COL_FOOTER}"
                 f"{truncate(footer_text(placed, listed, due, saying, auto), width)}"
                 f"{RESET}")
    return frame


def draw(frame: list[str], width: int):
    out = ["\x1b[?2026h", "\x1b[H"]
    for line in frame:
        out.append("\x1b[K")
        out.append(line)
        out.append("\r\n")
    if out[-1] == "\r\n":
        out.pop()
    out.append("\x1b[J")
    out.append("\x1b[?2026l")
    sys.stdout.write("".join(out))
    sys.stdout.flush()


def spare_sidebar(tm: Tmux, me: str, partner: str) -> bool:
    """True when another sidebar is the one this tab counts as its own.

    A tab is one agent and one sidebar, and the agent pane names which:
    `open_sidebar` writes the newest into its `@sticky_partner`. A sidebar
    the agent no longer names, while the one it does name is alive and
    pointing back, is a spare - two reloads at once left a dozen tabs with
    two or three of them - and closes itself. Anything less certain is
    left alone: a partner gone, or naming a pane that is not a sidebar of
    this tab, is a tab in the middle of changing, not a spare.
    """
    if not me:
        return False
    named = tm.option(partner, "@sticky_partner")
    if not named or named == me:
        return False
    return (tm.option(named, "@sticky_role") == "sidebar"
            and tm.option(named, "@sticky_partner") == partner)


def cmd_sidebar(args) -> int:
    tm = Tmux(args.socket)
    pane = args.pane
    if not pane:
        die("need --pane")
    project = resolve_project(tm, pane, args.project)
    # Not Store(project): a forked tab has a copy of its own, and showing the
    # project's notes here while every other command used the fork's would put
    # notes on screen that nothing could send.
    store = open_store(tm, pane, project, args.store)

    # tmux hooks nudge us through this pid instead of us polling hard; the
    # sidebar's own pane carries it too, so leaving copy mode here wakes us.
    self_pane = os.environ.get("TMUX_PANE")
    session_id = tm.option(pane, "@sticky_session")
    # What the *agent* calls this conversation, which is what names its
    # transcript. The same as ours where we chose it, and discovered later
    # where the agent chose its own.
    agent_session = tm.option(pane, "@sticky_agent_session") or session_id
    agent = agent_of(tm, pane)         # whose output this pane is drawing

    def agent_home() -> str:
        """Where this agent keeps what it writes down.

        Empty for a tab on this machine, where it is the home we are already
        in; a directory of ours for one in a container, whose home is a bind
        mount on this disk - so a transcript is a file either way and
        nothing below has to know which. Asked each time rather than held,
        because `C-g B` moves a running tab from one to the other and the
        answer has to be the one that is true now. Every caller is on a path
        that runs seconds apart at most, never per frame.
        """
        return tm.option(pane, "@sticky_home")
    # The mark is set when a tab is made, so a tab older than this code has
    # none. Setting it here too means `reload` is enough to bring one up to
    # date, rather than closing tabs to get a stripe in the status line.
    tm.ok("set-option", "-w", "-t", pane, "@sticky_mark", agent.mark)
    touched = 0.0
    asking, opened, asked_at = "", set(), 0.0   # see `ask_line`
    spare_checked = time.monotonic()     # see `spare_sidebar`

    # Which conversation the agent chose for itself, where choosing it was
    # never ours to do. The sidebar does this because it is the only thing
    # still alive after the tab is opened, and it already knows the pane;
    # `start` cannot, because at the moment it returns the agent has not
    # written anything yet. Asked here once and then answered by the loop
    # below - the two options are the only tmux calls this adds, and only on
    # a profile that has something to learn.
    launched = 0.0
    if agent.can_discover and session_id \
            and not tm.option(pane, "@sticky_agent_session"):
        stamp = tm.option(pane, "@sticky_launched")
        try:
            launched = float(stamp)
        except ValueError:
            launched = 0.0             # a tab from before this was recorded
    # Give up on a tab that is already older than the window: a sidebar
    # restarted by `reload` hours later would otherwise adopt whichever
    # conversation happens to be the newest on the machine.
    began = time.time()

    def still_hunting(found: str = "") -> bool:
        """Whether to keep asking what the agent calls this conversation.

        A tab whose agent chose its own id is asked for a minute after it
        started, and no longer: a sidebar restarted by `reload` hours later
        would otherwise adopt whichever conversation is newest on the
        machine.

        A profile that forks its transcript on resume is asked for a minute
        after *this sidebar* started as well, because that question is an
        exact one - which file carries our id - and cannot adopt the wrong
        conversation. It is also the only way a tab that was already running
        when this arrived ever learns the id it has really been using since
        it was last reopened.
        """
        if found:
            return False
        now = time.time()
        if launched and now - launched < DISCOVER_WINDOW:
            return True
        return agent.forks_on_resume and now - began < DISCOVER_WINDOW

    hunting = still_hunting()
    look_again = 0.0                   # monotonic; the first pass looks
    tm.ok("set-option", "-p", "-t", pane, "@sticky_sidebar_pid", str(os.getpid()))
    if self_pane:
        tm.ok("set-option", "-p", "-t", self_pane, "@sticky_sidebar_pid",
              str(os.getpid()))

    # tmux can only say "Claude printed" after 3.7c; where it cannot, the
    # sidebar has to keep looking, and this is the one thing that decides it.
    idle = (SIDEBAR_IDLE
            if tm.run("show-options", "-gqv", "@sticky_wake").strip() == "1"
            else SIDEBAR_TICK)

    def run(*command):
        """Another sticky command, against this tab. Defined once: the keys
        reach for it, and so does the clock."""
        subprocess.run([self_path(), *command,
                        "--pane", pane, "--project", project,
                        "--socket", tm.socket],
                       capture_output=True, text=True)

    raw_mode = sys.stdin.isatty()
    old_attrs = None
    if raw_mode:
        import termios
        import tty
        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)

    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.signal(signal.SIGUSR1, lambda *_: None)

    def let_go() -> None:
        """Take this pid off the panes - where it is still this one's.

        A sidebar going away is often not the last word on its tab: reload
        kills the old one while the new one starts, and a spare closes
        beside the one that stays. Either way the agent pane may already
        name the other sidebar, and clearing that would leave it never
        woken again - tabs that only drew when something else happened to
        poke them.
        """
        for owner in (pane, self_pane):
            if owner and tm.option(owner, "@sticky_sidebar_pid") == str(
                    os.getpid()):
                tm.ok("set-option", "-p", "-u", "-t", owner,
                      "@sticky_sidebar_pid")

    def hangup(*_):
        # Killed with the pane rather than closed: the finally below will not
        # run, so the pid has to be taken off the panes here or it outlives
        # the process that owns it.
        let_go()
        os._exit(0)

    signal.signal(signal.SIGHUP, hangup)
    # cbreak leaves ISIG on, so C-c would raise SIGINT and end the pane. Close
    # this with q instead; C-c is far too easy to hit by accident in here.
    if raw_mode:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.set_wakeup_fd(wake_w)

    sys.stdout.write("\x1b[?25l")
    sys.stdout.flush()
    last_sig = None
    last_mtime = -1.0
    notes: list[dict] = []
    placed: list[dict] = []
    placed_view: tuple | None = None   # the screen those placements are of
    help_mode: bool | None = None      # None = automatic (help until first note)
    scroll = 0                         # rows back through the note history
    cursor: str | None = None          # the note the keyboard acts on
    shown: list[str] = []              # ids the last frame actually drew
    settle_at = 0.0                    # one more pass once output has settled
    scrolled_at: int | None = None     # history size when you scrolled back
    fresh = 0                          # what Claude has printed since then
    said_fresh = -1                    # ... and what the status line was told
    last_placed = 0.0                  # when the notes were last put on rows
    # Treated as though it had just printed, so the first quiet is looked
    # at like any other: a tab whose notice was already on screen when this
    # started - a reload, or an agent that ran out before the sidebar was
    # open - would otherwise never be examined at all.
    printed_at = time.monotonic()      # when the agent last said anything
    last_screen = None                 # ... and what it looked like then
    settled = False                    # ... and whether any of it was news
    woke = time.time()                 # when a pass last ran, by the wall
    said_done = False                  # ... and whether its tab has been told
    # Counted on the pane, so a sidebar restarted by `reload` does not hand
    # an agent three more attempts than it was given.
    tries = int(tm.option(pane, "@sticky_continue_tries") or 0)
    armed_on = ""                      # the notice those attempts were for
    # What the clock was set for, and when that was last confirmed. A reason
    # can go away: output scrolls the notice off, a new turn starts, the
    # agent writes that the limit has lifted - and a clock left standing then
    # sends a word into a conversation that is already talking.
    armed_saw = without_animation(
        tm.option(pane, "@sticky_continue_saw") or "").strip()[:60]
    reasoned = 0.0
    # The screen the last `continue` of an arm's was typed at. A stop whose
    # screen is that one again is a poke that achieved nothing - see
    # `carry_on` - and a sidebar that has only just started has no such
    # screen, which costs one extra poke and never a wrong one.
    auto_saw = ""
    auto_at = 0.0                      # ... and when, by `now`'s clock
    ours = False                       # whether this turn is the clock's own
    last_pass = 0.0                    # when a full pass last cost tmux calls
    replace = True                     # ... and whether that is due again
    away = False                       # a tab in the background: not drawn
    busy = SIDEBAR_BUSY
    stale = True                       # ... so placed again on arriving

    try:
        while True:
            # Is Claude still there, and is this pane in a mode or panned:
            # two questions, one invocation, because what a tmux call costs
            # is the process it starts and not the answer it gives.
            #
            # The pan offset is the first row the terminal shows, and is
            # empty unless the window is taller than the client.
            top, mode, view = 0, "0", None
            try:
                if self_pane:
                    # Three questions, one invocation. The third is what
                    # `placements` would otherwise send a whole round trip of
                    # its own to ask, and a round trip is nearly all of what
                    # a tmux call costs.
                    alive, raw, view = tm.formats(
                        (pane, "#{pane_id}\t#{pane_in_mode}\t#{window_active}"
                         "\t#{@sticky_send_at}\t#{@sticky_send_at_off}"
                         "\t#{@sticky_log}\t#{pane_width}x#{pane_height}"
                         "\t#{@sticky_autocontinue}\t#{session_attached}"),
                        (self_pane, "#{pane_in_mode}\t#{window_offset_y}"),
                        (pane, VIEW_FORMAT))
                    mode, _, offset = raw.partition("\t")
                    top = int(offset) if offset.isdigit() else 0
                else:
                    alive, view = tm.formats(
                        (pane, "#{pane_id}\t#{pane_in_mode}\t#{window_active}"
                         "\t#{@sticky_send_at}\t#{@sticky_send_at_off}"
                         "\t#{@sticky_log}\t#{pane_width}x#{pane_height}"
                         "\t#{@sticky_autocontinue}\t#{session_attached}"),
                        (pane, VIEW_FORMAT))
            except RuntimeError:
                break              # before 3.8, asking about a gone pane errors
            alive, _, reading = alive.partition("\t")
            reading, _, looking = reading.partition("\t")
            looking, _, due = looking.partition("\t")
            due, _, stood = due.partition("\t")
            stood, _, logging = stood.partition("\t")
            logging, _, size = logging.partition("\t")
            size, _, armed = size.partition("\t")
            armed, _, attached = armed.partition("\t")
            logging, size = logging.strip(), size.strip()
            # Asked for in advance: how many more times this tab should say
            # `continue` when the agent stops of its own accord. Read every
            # pass rather than held, because `C-g a` is pressed while this
            # loop is running and the option is the only thing both ends
            # share. `carry_on` writes it back, so the count that comes back
            # next pass is the one it left.
            armed = armed.strip()
            auto = int(armed) if armed.lstrip("-").isdigit() else 0
            # `<when>:<tab>:<what>`. With nothing to say it is the pending
            # notes that go; with a word, that word - the two want the same
            # clock, the same footer and the same way of being called off.
            #
            # Stood down, the very same value moves to `@sticky_send_at_off`
            # and nothing reads it but the row that draws it struck out.
            # Kept rather than thrown away because a clock you turned off is
            # one you may well want back, and the time it was set for is not
            # something you should have to remember.
            struck = not due.strip() and bool(stood.strip())
            at, _, rest = (stood if struck else due).strip().partition(":")
            to_tab, _, saying = rest.partition(":")
            showing = float(at) if at.replace(".", "", 1).isdigit() else 0.0
            deadline = 0.0 if struck else showing
            if alive.strip() != pane:
                break
            # A tab in the background still has to read its screen - that is
            # how it knows the agent finished, hit a limit or is owed its
            # `continue` - but nobody sees its notes, so it neither places
            # nor draws them, and reads less often. Arriving wakes it, and
            # the first pass there catches up. With nobody attached there is
            # no tab in front, and every one stays drawn for whoever comes.
            away = looking.strip() != "1" and attached.strip() not in ("", "0")

            # Has the agent asked for a path? A fenced one cannot run
            # `grant`, so it leaves a file in its home and this is where the
            # file is found. Every couple of seconds and not every pass: it
            # is a directory listing, and the home behind it is a tmux call.
            # Said once on the message line as well, because a tab in the
            # background has no sidebar anybody is looking at.
            if time.monotonic() - asked_at >= ASK_EVERY:
                asked_at = time.monotonic()
                home = agent_home()
                waiting = requests_for(home, project) if home else []
                asking = ask_line(waiting)
                fresh = {request["file"] for request in waiting} - opened
                if fresh:
                    # The review, opened for you: once for each request and
                    # not again, so one you put off stays put off - it is on
                    # the row below and `C-g G` brings it back.
                    opened |= fresh
                    tm.ok("display-message",
                          f"sticky: {agent.short} asks - {asking}"
                          .replace("#", "##"))
                    tm.ok("run-shell", "-b", " ".join(shell_quote(word)
                          for word in (self_path(), "grant", "--ask",
                                       "--socket", tm.socket,
                                       "--pane", pane)))

            # How much Claude has printed since you scrolled back. The view
            # holds still while you read, and tmux's scroll position does not
            # move as lines arrive, so this is the only thing that knows.
            history = parse_view(view)[0] if view else 0
            if reading.strip() == "1":
                if scrolled_at is None:
                    scrolled_at = history
            else:
                scrolled_at = None
            fresh = (max(0, history - scrolled_at)
                     if scrolled_at is not None else 0)
            if fresh != said_fresh:
                # A window option, read back by `status-right`. The status
                # line is redrawn on its own slow clock, so it is asked to
                # look now - both are one tmux call, and only when the
                # number actually changes.
                if fresh:
                    tm.ok("set-option", "-w", "-t", pane,
                          "@sticky_new", str(fresh))
                else:
                    tm.ok("set-option", "-w", "-u", "-t", pane, "@sticky_new")
                tm.ok("refresh-client", "-S")
                said_fresh = fresh

            mtime = store.mtime()
            if mtime != last_mtime:
                # A note with no text is one that is being typed right now,
                # in a prompt of its own - or one whose prompt died before it
                # got any. Neither is a note yet: drawing it puts a row that
                # says nothing under a count that says one is pending, and
                # nothing will ever send it.
                notes = [n for n in store.load() if n["note"].strip()]
                last_mtime = mtime
                scroll = 0
                replace = True         # different notes, so place them again


            # While you are selecting text in here, hold completely still: a
            # redraw under a selection makes it jump or disappear.
            if mode == "1":
                if raw_mode:
                    ready, _, _ = select.select([sys.stdin, wake_r], [], [],
                                                idle)
                    # Both ends have to be drained. Claude printing fills
                    # stdin with wake bytes, and leaving them there makes
                    # every select return at once - a spin at full speed,
                    # three tmux processes a pass, for as long as the
                    # selection is held.
                    for fd in (wake_r, sys.stdin.fileno() if
                               sys.stdin in ready else None):
                        if fd is None:
                            continue
                        try:
                            os.read(fd, 4096)
                        except (BlockingIOError, OSError):
                            pass
                else:
                    time.sleep(SIDEBAR_FROZEN_TICK)
                last_sig = None                 # redraw once the mode is left
                continue

            width, height = terminal_size()
            top = max(0, min(top, height - 2))
            # Scrolled back through the history, the pane is a note list, not a
            # map of the screen: leave the placements alone until you come back.
            # Reacting to the first line Claude prints should be immediate;
            # working this hard for every line of a long reply should not.
            # Placing is what costs - a capture of the pane and every note
            # matched against it - so while output keeps arriving it happens
            # at most every SIDEBAR_BUSY, and the settle pass afterwards does
            # it once more against the screen that has stopped moving.
            now = time.monotonic()
            busy = SIDEBAR_AWAY if away else SIDEBAR_BUSY
            due = (replace or (not placed and not away)
                   or now - last_placed >= busy)
            if due:
                try:
                    visible, top_abs, pane_h = pane_view(tm, pane, view)
                except RuntimeError:
                    break
                # What the pane says, rather than that something was
                # written to it. tmux fires `pane-activity` for every byte
                # an agent sends, and an agent redrawing its input box
                # sends plenty that leave the screen exactly as it was -
                # counting those as output marks a tab finished that never
                # started. Comparing the text is the only way to tell,
                # and it is free here: the capture had to be taken anyway.
                # Less whatever is only animating: see `without_animation`.
                # Codex draws snow around its prompt box for ever, so a tab
                # of its own was never once quiet - and everything that keys
                # off going quiet, the read mark and the clock alike, never
                # happened there at all.
                screen = without_animation("\n".join(visible))
                # A pass that arrives long after the one before it was not
                # waiting: the machine slept, or this process was stopped.
                # Said out loud in the log because what follows a wake is
                # what is under suspicion - agents draw clocks, and a clock
                # that jumps by hours in one step looks exactly like an
                # answer arriving.
                gap = time.time() - woke
                woke = time.time()
                if logging and gap > max(idle, SIDEBAR_IDLE) * 2 + 5:
                    to_log(logging, pane, size, f"back after {gap:.0f}s away")
                if screen != last_screen:
                    if logging:
                        to_log(logging, pane, size,
                               "first look" if last_screen is None
                               else "the screen changed",
                               (last_screen or "").split("\n"),
                               screen.split("\n"))
                    # The first look is the baseline, not news. It still
                    # starts the clock, because a limit notice already on
                    # screen is the whole point of
                    # examining the first quiet - but a tab that has sat
                    # there saying the same thing since yesterday has not
                    # just said it, and `reload` restarting every sidebar
                    # at once would otherwise light up every tab in the
                    # list.
                    if last_screen is not None:
                        settled = True
                        if said_done:
                            # Talking again: whatever it was finished with,
                            # it is not finished now.
                            tm.ok("set-option", "-w", "-u", "-t", pane,
                                  "@sticky_done")
                            said_done = False
                    last_screen = screen
                    printed_at = now
                if scroll == 0 or not placed:
                    # Placing is what costs in here - every note matched
                    # against every row it might sit on - and a screen that
                    # has not moved places them exactly where it did last
                    # time. Worth the comparison: a tab nobody is looking
                    # at, printing nothing, was paying that bill twice a
                    # second, and with a few hundred notes in the store the
                    # bill is most of a second.
                    seen_now = (screen, top_abs, pane_h)
                    if away:
                        stale = True
                    elif (replace or stale or not placed
                          or seen_now != placed_view):
                        stale = False
                        placed = resolve(visible, top_abs, pane_h, notes,
                                         pane)
                        placed_view = seen_now
                    last_placed, replace = now, False

            show_help = (not notes) if help_mode is None else help_mode
            hits: list[dict] = []
            if away:
                frame = []                      # nobody to draw it for
            elif show_help:
                # The clock goes on the help screen too. It is the one thing
                # in here that acts while nobody is looking, so reading the
                # keys should not be a way to stop hearing about it.
                coming = asking or due_line(showing, saying, sum(
                    1 for p in placed if p["note"]["status"] == "pending"
                    and not p["note"].get("deleted")), struck) \
                    or auto_line(auto)
                frame = ([""] * top
                         + build_help(width, height - top - bool(coming),
                                      agent))
                if coming:
                    hits.append({"row": len(frame), "id": CLOCK_HIT,
                                 "x": 0, "onscreen": True})
                    frame.append(
                        f"{COL_PENDING}{truncate(coming, width)}{RESET}")
                frame.append(f"{COL_FOOTER}"
                             f"{truncate(footer_text(placed, due=deadline, saying=saying, auto=auto), width)}"
                             f"{RESET}")
            else:
                # Beginners need telling how to send; once nothing is
                # pending there is nothing to send and the row goes back.
                pending = any(p["note"]["status"] == "pending"
                              and not p["note"].get("deleted") for p in placed)
                hint = (f"s submits \u00b7 C-g s from {agent.short}"
                        if pending else None)
                # Page the band until whatever the cursor is on is on screen:
                # what you would act on and what you can see must not differ.
                order = [q["id"] for q in history_order(placed)]
                for _ in range(len(order) + 2):
                    hits.clear()
                    frame = build_frame(placed, width, height, scroll, hits,
                                        top, hint, cursor, showing, saying,
                                        struck, auto, asking)
                    shown = [h["id"] for h in hits]
                    if cursor is None or cursor in shown or not shown:
                        break
                    if cursor not in order:
                        cursor = None
                        continue
                    older = order.index(cursor) < order.index(shown[0])
                    moved = scroll + 1 if older else max(0, scroll - 1)
                    if moved == scroll:
                        break
                    scroll = moved
            shown = [h["id"] for h in hits]
            signature = (width, height, tuple(frame))
            if away:
                last_sig = None                 # drawn again on arriving
            elif signature != last_sig:
                draw(frame, width)
                last_sig = signature
                if self_pane:
                    store.save_hits(self_pane, hits)
                if logging:
                    to_log(logging, pane, size,
                           f"drew ({1000 * (time.monotonic() - now):.0f}ms "
                           f"since the pass began)")

            now = last_pass = time.monotonic()

            # Printed, then went quiet: the nearest thing to "finished" that
            # holds for every agent, since a bell is a thing an agent may or
            # may not ring. Not said of the tab being looked at - there is
            # nothing to tell somebody who is already watching - and the
            # window option is cleared by tmux the moment that tab is
            # selected.
            # Being on the tab only counts as watching it if you are
            # watching the end of it. Scrolled back through the history you
            # are reading something else, and what arrived while you were
            # there is exactly what you would want the mark to tell you.
            watching = looking.strip() == "1" and reading.strip() != "1"
            if printed_at and now - printed_at >= DONE_QUIET:
                # An agent stops for two reasons: it finished, or it ran out
                # of turns. This is the moment to tell which, because the
                # notice is the last thing it printed - and the answer is
                # what makes the difference between a tab worth reading and
                # one worth waiting on.
                if not deadline and not struck:
                    # What the agent wrote down beats what is on its screen.
                    # A transcript keeps a notice as a record of its own,
                    # where prose that merely mentions a limit is a message -
                    # a distinction no reading of the screen can make, and
                    # the one that had a tab typing `continue` at a
                    # conversation that was waiting for nothing. Where the
                    # notice says the agent will carry on by itself, which
                    # Claude Code now does, there is nothing for a clock of
                    # ours to do but poke a conversation already coming back.
                    told, itself = limit_notice(agent, project,
                                                agent_session, agent_home())
                    if itself:
                        said, saw = "", ""
                    elif told:
                        said, saw = reset_notice([told])
                    elif agent.notice_path:
                        # It keeps a record, and there is nothing in it: then
                        # nothing has happened. What is on the screen is the
                        # agent talking, and an agent talking *about* limits
                        # uses the same words as one that has hit theirs -
                        # which is how a tab came to set a clock off a
                        # message explaining this very bug.
                        said, saw = "", ""
                    else:
                        try:
                            tall = int(tm.fmt(pane, "#{pane_height}") or 0)
                            said, saw = reset_notice(
                                tm.capture(pane, -RESET_ROWS, tall - 1,
                                           joined=True))
                        except (RuntimeError, ValueError):
                            said, saw = "", ""
                    # Nothing at all where it has been turned off: some
                    # people would rather come back to a tab that stopped
                    # than to one that carried on without them.
                    if said and not arms_itself(tm):
                        said = ""
                    # The same notice twice is one notice. An agent that got
                    # past its limit leaves the old one on screen above the
                    # answer, and a clock set off that would sit out a whole
                    # day waiting for a limit that lifted hours ago.
                    fresh = said if said and said != armed_on else ""
                    when = when_to_send(fresh) if fresh else 0.0
                    if when and tries < CONTINUE_TRIES:
                        tries += 1
                        armed_on = said
                        deadline = when + CONTINUE_GRACE
                        saying = CONTINUE_WORD
                        # The clock goes on last. It is what everything
                        # else keys off - the footer, the tab's mark, a
                        # sidebar starting up - so by the time it is there
                        # the count that belongs with it is there too.
                        tm.ok("set-option", "-p", "-t", pane,
                              "@sticky_continue_tries", str(tries))
                        # The row it read this off. Nothing uses it; it is
                        # here so that the next time a tab arms itself for
                        # no reason anybody can see, the reason is on the
                        # pane rather than three thousand rows up a
                        # scrollback that has since been overwritten.
                        tm.ok("set-option", "-p", "-t", pane,
                              "@sticky_continue_saw", saw[:200])
                        armed_saw = without_animation(saw).strip()[:60]
                        reasoned = now
                        tm.ok("set-option", "-w", "-t", pane,
                              "@sticky_waiting", "1")
                        tm.ok("set-option", "-p", "-t", pane,
                              "@sticky_send_at",
                              f"{deadline:.0f}::{CONTINUE_WORD}")
                        # The frame for this pass has already been drawn,
                        # and the next one would otherwise be at the
                        # deadline itself - hours of a footer that does not
                        # mention the thing it is waiting for.
                        last_sig = None
                        settle_at = time.monotonic() + SIDEBAR_SETTLE
                        if logging:
                            to_log(logging, pane, size,
                                   f"armed for {said} (try {tries}), off: "
                                   f"{saw[:80]!r}")
                    elif not when:
                        if ours:
                            # The turn the clock itself asked for. That it
                            # ended quietly is the clock working, and not
                            # somebody coming back to the tab.
                            ours = False
                        elif tries:
                            # Somebody's own turn ended here, so the agent
                            # is in use again and the three start over.
                            # Without this a tab that ran out once last
                            # night spends the rest of its life one strike
                            # from the end.
                            tries, armed_on = 0, ""
                            tm.ok("set-option", "-p", "-u", "-t", pane,
                                  "@sticky_continue_tries")
                            tm.ok("set-option", "-p", "-u", "-t", pane,
                                  "@sticky_continue_saw")
                        if auto:
                            # Nothing is waiting on a limit and the agent has
                            # stopped, so this is the stop somebody armed for.
                            # Last of all in here: the bookkeeping above is
                            # about the turn that just ended, and this starts
                            # the next one.
                            #
                            # How long the turn we started kept printing,
                            # which is what tells a turn of work from a word
                            # echoed back at us. Unarmed until we have poked
                            # once, because the first stop is somebody's own
                            # turn ending and there is nothing to judge.
                            worked = (not auto_at
                                      or printed_at - auto_at >= AUTO_WORKED)
                            auto, auto_saw, why_auto = carry_on(
                                tm, pane, auto, last_screen or "", auto_saw,
                                worked)
                            ours = bool(auto_saw)
                            # On the same clock as `printed_at`, which is
                            # the one thing this is ever compared with.
                            # Mixed with `time.time()` the difference is a
                            # number in the billions, every turn reads as
                            # having achieved nothing, and an arm of five
                            # spends one.
                            auto_at = now if auto_saw else 0.0
                            if logging and why_auto:
                                to_log(logging, pane, size, why_auto)
                if not said_done and not watching and settled:
                    tm.ok("set-option", "-w", "-t", pane, "@sticky_done", "1")
                    said_done = True
                    if logging:
                        to_log(logging, pane, size, "marked unread")
                printed_at = 0.0
            if said_done and watching:
                # Come back to the end of it, and the question is answered.
                # The hooks cannot see this one: no window was selected and
                # no pane took focus - the scroll simply ended.
                tm.ok("set-option", "-w", "-u", "-t", pane, "@sticky_done")
                said_done = False
                if logging:
                    to_log(logging, pane, size, "mark cleared: you came back")

            # While a clock of sticky's own stands, the reason for it is
            # looked for again - not every pass, which for a transcript is a
            # file read, but often enough that a tab does not sit all night
            # on a notice that went away ten minutes in. A clock you set
            # yourself with `t` is left alone: you are the reason for that one.
            if (deadline and saying and not struck
                    and now - reasoned >= REASON_EVERY):
                reasoned = now
                if not still_limited(agent, project, agent_session,
                                     last_screen or "", armed_saw,
                                     agent_home()):
                    deadline, saying, armed_saw = 0.0, "", ""
                    tm.ok("set-option", "-p", "-u", "-t", pane,
                          "@sticky_send_at")
                    tm.ok("set-option", "-w", "-u", "-t", pane,
                          "@sticky_waiting")
                    last_sig = None
                    if logging:
                        to_log(logging, pane, size,
                               "stood down: the limit notice has gone")

            # A batch with a time on it. The clock is the sidebar's to
            # watch because it is the only part of sticky that is awake
            # between one keypress and the next.
            if deadline and time.time() >= deadline:
                tm.ok("set-option", "-p", "-u", "-t", pane, "@sticky_send_at")
                tm.ok("set-option", "-w", "-u", "-t", pane, "@sticky_waiting")
                if saying:
                    say_to(tm, pane, saying)
                    ours = True           # the turn this starts is not a
                    #                       person's, so it spends no strike
                else:
                    run("commit", "--send", "--quiet",
                        *(("--to-tab", to_tab) if to_tab else ()))
                last_mtime = -1.0
                last_sig = None

            if now - spare_checked > 60:
                # A minute, and never sooner: `open_sidebar` names the new
                # pane on the agent's a moment after the split, and a new
                # sidebar asking in that moment would read itself as spare.
                spare_checked = now
                if spare_sidebar(tm, self_pane or "", pane):
                    tm.ok("kill-pane", "-t", self_pane)
                    break
            if session_id and now - touched > 60:
                # Still open, as of now - and where it is sitting, so that a
                # set put back by `resume` comes back in the order it sat in.
                # Asked here rather than held from the start because a tab
                # can be moved: tmux's own `swap-window` renumbers it, and
                # the record should follow rather than send it back to where
                # it was opened a week ago. One format a minute, per tab.
                seat = tm.fmt(pane, "#{window_index}").strip()
                record_window(session_id,
                              **({"index": int(seat)} if seat.isdigit()
                                 else {}))
                touched = now
            if hunting and now >= look_again:
                # One glob and one first line, a few seconds apart. Off the
                # hot path on purpose: it runs after the frame is on screen,
                # never before one is drawn.
                found = discover_session(agent, launched, agent_home(),
                                         project=project, named=agent_session)
                if found and (agent.name, found) in conversations_open(
                        tm, but=pane):
                    # Another tab's conversation, not this one's: all a
                    # database can be asked is the newest conversation in
                    # this project, and two tabs started there a moment
                    # apart both get the same answer until this one has
                    # written its own. Adopted, both records would reopen
                    # one conversation twice. Asked again next time round.
                    found = ""
                if found:
                    # Only the window record, and only in a field of its
                    # own. The notes stay in the `tab-` directory they were
                    # written to - moving a store would strand the notes
                    # already on screen, and this id is for reopening the
                    # agent's conversation and nothing else.
                    record_window(session_id, agent_session=found)
                    tm.ok("set-option", "-p", "-t", pane,
                          "@sticky_agent_session", found)
                    agent_session = found
                hunting = still_hunting(found)
                look_again = now + DISCOVER_EVERY
            # Nothing is on a clock, bar the minute above. tmux says when
            # Claude has printed (`pane-activity` sends a byte here), when a
            # mode is entered or left, and when the room changed; every
            # command that writes a note signals as it writes. The long
            # timeout is not a poll but the seatbelt: a wake that never
            # arrives would otherwise leave this pane showing yesterday.
            timeout = idle
            if settle_at:
                timeout = max(0.0, min(timeout, settle_at - now))
            if printed_at:
                # Nothing else would wake this: silence is the signal, so
                # the clock has to be set for it.
                timeout = max(0.0, min(timeout,
                                       printed_at + DONE_QUIET - now))
            if deadline:
                timeout = max(0.0, min(timeout, deadline - time.time()))
            if hunting:
                # The one thing here that is on a clock, and only while a
                # tab is young and its id still unknown: nothing in tmux can
                # say "the agent has written its transcript now", so the next
                # look has to be waited for rather than waited on. It goes
                # back to being woken as soon as the id is found or given up.
                timeout = max(0.0, min(timeout, look_again - now))
            if not raw_mode:
                time.sleep(timeout)
                continue

            ready, _, _ = select.select([sys.stdin, wake_r], [], [], timeout)
            if settle_at and time.monotonic() >= settle_at:
                settle_at = 0.0
                last_sig = None                 # force one exact pass
                replace = True                  # against a still screen
            if wake_r in ready:
                try:
                    os.read(wake_r, 4096)
                except BlockingIOError:
                    pass
                if logging:
                    to_log(logging, pane, size, "woken (signal)")
                settle_at = time.monotonic() + SIDEBAR_SETTLE
            if sys.stdin in ready:
                key = read_key(sys.stdin.fileno())
                if key == "\x00":
                    # Not a key: the `pane-activity` hook saying Claude has
                    # printed. tmux fires it once per server loop for as long
                    # as output keeps arriving, so a burst reaches us as a run
                    # of these, and one pass answers all of them - taking them
                    # one at a time would cost a pass each. Anything that is
                    # not a wake stops the draining and is read as the key it
                    # is, so nothing you typed is swallowed with them.
                    stash = None
                    while select.select([sys.stdin], [], [], 0)[0]:
                        byte = os.read(sys.stdin.fileno(), 1)
                        if byte != b"\x00":
                            stash = byte or None
                            break
                    # Only a reason to go and look. Whether anything
                    # actually changed is answered by the pass, against the
                    # screen itself.
                    settle_at = time.monotonic() + SIDEBAR_SETTLE
                    if stash is None:
                        # Output and nothing else. Going round again would
                        # cost a tmux round trip and a whole frame, and with
                        # placing already throttled neither could say
                        # anything the last one did not - so a long reply is
                        # answered at the rate notes are placed rather than
                        # once per line. Waiting here rather than at the foot
                        # of the loop is what keeps the tmux call out of it.
                        while True:
                            left = last_pass + busy - time.monotonic()
                            if left <= 0:
                                break
                            ready, _, _ = select.select(
                                [sys.stdin, wake_r], [], [], left)
                            if not ready or wake_r in ready:
                                # A note was written, or the wait is up.
                                # Either way the pass is owed now; the wake
                                # byte is drained at the foot as always.
                                break
                            byte = os.read(sys.stdin.fileno(), 1)
                            if byte != b"\x00":
                                stash = byte or None
                                break
                            settle_at = time.monotonic() + SIDEBAR_SETTLE
                    if stash is None:
                        continue
                    key = read_key(sys.stdin.fileno(), first=stash)
                if show_help:             # any key returns to the notes
                    help_mode = False
                    last_sig = None
                    continue

                order = [p["id"] for p in
                         sorted(placed,
                                key=lambda p: p["note"].get("abs_line", 0))]
                if key in ("up", "k", "down", "j", "pgup", "pgdn",
                           "home", "end"):
                    # The wheel pans freely; the first key after that puts the
                    # cursor back on something you can actually see.
                    if cursor not in shown:
                        cursor = shown[0] if shown else (
                            order[-1] if order else None)
                    elif order:
                        step = {"up": -1, "k": -1, "down": 1, "j": 1,
                                "pgup": -max(1, len(shown)),
                                "pgdn": max(1, len(shown))}.get(key, 0)
                        at = order.index(cursor) if cursor in order else 0
                        if key == "home":
                            at = 0
                        elif key == "end":
                            at = len(order) - 1
                        else:
                            at = max(0, min(len(order) - 1, at + step))
                        cursor = order[at]
                    last_sig = None
                    continue

                if key == "\x19":                          # wheel up: pan only
                    scroll += 1
                    last_sig = None
                if key == "\x05":                        # wheel down: pan only
                    scroll = max(0, scroll - 1)
                    last_sig = None
                if key == "q":            # not C-c: too easy to hit by mistake
                    break
                if key == "r":
                    last_mtime = -1.0
                    last_sig = None
                if key in ("?", "h"):
                    help_mode = not ((not notes) if help_mode is None
                                     else help_mode)
                    last_sig = None
                if key in ("g", "esc", "G"):             # back to the live map
                    scroll = 0
                    cursor = None
                    last_sig = None
                if key in ("\t", ">"):
                    tm.ok("next-window")
                if key == "<":
                    tm.ok("previous-window")
                if cursor and key in ("\r", "\n"):                     # edit
                    run("click", "--edit", "--id", cursor)
                    last_mtime = -1.0
                    last_sig = None
                if cursor and key == " ":            # show me where it came from
                    run("click", "--id", cursor)
                if cursor and key == "x":
                    notes = store.load()
                    for note in notes:
                        if note["id"] == cursor:
                            note["deleted"] = not note.get("deleted")
                    store.save(notes)
                    last_mtime = -1.0
                    last_sig = None
                if key == "F":                            # same key as C-g F
                    run("fork", "--quiet")
                    last_sig = None
                if key == "u":                            # same letter as C-g u
                    run("uncommit")
                    last_mtime = -1.0
                    last_sig = None
                if key == "S":            # send it and press Enter as well
                    run("commit", "--send")
                    last_mtime = -1.0
                    last_sig = None
                if key == "s":                            # same letter as C-g s
                    run("commit")
                    last_mtime = -1.0
                    last_sig = None
                if key == "t":            # t for the time it will go at
                    # Opens a prompt and returns; what it asks for is set
                    # from in there, and the footer says so when it is.
                    run("commit", "--ask-at")
                if typing_through(key):
                    # Cross to the chat and let the keystroke through. The
                    # pane is selected first so everything after it goes
                    # there too: what this answers is somebody who started
                    # typing a message with their eye on the notes.
                    tm.ok("select-pane", "-t", pane)
                    tm.ok("send-keys", "-t", pane, "-l", key)
                    continue

    except KeyboardInterrupt:
        pass
    finally:
        # Nothing must be left pointing at this process: the pid outlives it
        # in the option, the system reuses pids, and what the hooks send is
        # SIGUSR1 - fatal to anything that did not ask for it.
        let_go()
        signal.set_wakeup_fd(-1)
        sys.stdout.write("\x1b[?25h\x1b[0m")
        sys.stdout.flush()
        if old_attrs is not None:
            import termios
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_attrs)
    return 0
