# Working on sticky-chat

Mechanism and reasoning. `README.md` is the guide for using the tool, and
`.github/CONTRIBUTING.md` is what to do before opening a pull request: how to
set up, what to run, and what a change is expected to come with.
`.github/SECURITY.md` covers reporting a vulnerability - GitHub finds it
there and links it from the repository itself, so the root stays down to
what a reader opens.

## Layout

| path | what it is |
|---|---|
| `src/sticky_chat/` | the program, standard library only; `__init__.py` re-exports so it reads as one namespace |
| `bin/sticky-chat`, `bin/sticky` | launchers that run it straight from a checkout; the same program under both names |
| `tests/` | the suite: `conftest.py` holds the fixtures, the rest split by subject |
| `pyproject.toml` | packaging, the `sticky-chat` and `sticky` console scripts, and the ruff and pytest settings |
| `PLAN.md` | the design |
| `NOTES.md` | the research behind it |
| `tmux/` | a local clone of upstream tmux, kept for reading the source; gitignored, and nothing at runtime looks at it |

At runtime everything sticky-chat owns lives under `~/.sticky`
(`STICKY_HOME`): the generated `tmux.conf`, your own `user.conf`, and one
directory per project, holding one directory per conversation with that
conversation's `notes.json` and `sidebar-rows.json`.

Installed (`pip install .`) the console scripts are the entry point; from a
checkout `bin/sticky-chat` is. Either way `self_path()` records whichever
was used in the generated tmux config, so a session keeps working without
reinstalling. `sticky` is the same program under a shorter name, which is
what makes `sticky codex ~/proj` read the way it does.

The files, in dependency order - each one imports only from those above it:

| file | what is in it |
|---|---|
| `util.py` | colours, text measuring and wrapping, raw key reading, `die` |
| `tmux.py` | the `Tmux` wrapper; nothing else talks to tmux |
| `agents.py` | one profile per coding agent: everything that is Claude's rather than ours, including where it writes its transcript |
| `clipboard.py` | `pbcopy` / `wl-copy` / `xclip` / `xsel` |
| `sandbox.py` | the fence around an agent: which one, how to build it, and how a fenced command line reads back |
| `store.py` | `Store`, which store a pane is showing, and the tab records |
| `placement.py` | which row on screen a note belongs to |
| `sidebar.py` | what the right-hand pane draws, and its keys |
| `config.py` | the generated tmux config, and sizing the window |
| `commands.py` | one function per subcommand |
| `cli.py` | argument handling: what is ours and what is Claude's |

`main` dispatches to `cmd_*` functions through
`build_parser`. `Tmux` wraps `tmux -L <socket> …` and does all the talking;
`Store` is the note file, written atomically through a temporary file and
`os.replace`. Every subcommand that acts on notes takes `--pane` and
`--socket` so a key binding can hand it a context, and `--quiet` where tmux would otherwise
print its stdout into the pane.

## Which notes a pane sees

A note quotes one conversation's output, so it belongs to that conversation.
A note's remembered row is `history_size + offset`, which counts from the
top of one pane's scrollback and means nothing in another - and notes now
outlive panes, since a conversation gets resumed, reloaded and reopened. So
a note records the pane its position was taken in, and `resolve` treats a
position from any other pane as no position at all. Believed, it put notes
below the bottom of a pane they had never been shown in, where they stayed
for ever: five of them in the author's own store, pinned at rows 4357-5321
of a pane whose whole history was 3876 lines.

`session_dir(project, session)` puts it in
`<project store>/<claude session id>/`, and `cmd_start` writes that path onto
both panes as `@sticky_store`; every later command reads it back through
`open_store`, so nothing else has to know how the name is built. A command
with no pane at all — `echo … | sticky-chat add` from a plain shell — has
nothing to read it from, so `open_store` asks `sidebar_showing` which tab is
open on the project and joins that one. The project's own `notes.json` is
where it lands only when no tab is open, because a note in a store nobody
is drawing is a note you can neither see nor send. Three
consequences fall out of the one rule:

- a new tab on a project already open elsewhere starts with an empty
  sidebar, because its id is new;
- `resume` reopens the conversation by id (`--resume <id>`), so the same id
  finds the same directory and the notes are there again, whether or not the
  window record still remembers the path;
- `fork` copies the still-pending notes into the directory named after the
  fork's own new id, so the two tabs diverge from that point.

A bare `--continue` is the gap: Claude picks the id and never tells us, so
the tab gets a `tab-<random>` directory instead and only the window record
leads back to it. A note taken with no tab at all (`sticky-chat add` from
a plain shell) has no conversation to belong to, and falls back to the
project's own `notes.json`.

## The reload loop

`C-g r`, or `sticky-chat reload`, is what to press while changing the
script. It rewrites `~/.sticky/tmux.conf` from `CONFIG_TEMPLATE`,
`source-file`s it into the running server, then kills and reopens every
sidebar so each comes back running the current code, keeping its width,
project and note store. The Claude panes are never touched, so it is safe
mid-conversation.

Edit, `C-g r`, look. Only changes to `cmd_start` itself need a new tab.

## Running the tests

```sh
pytest                        # everything, about a minute
pytest -m "not integration"   # the pure half, about a tenth of a second
```

No attached terminal is needed. The integration half kills and starts its
own tmux server on the `stickytest` socket, points `STICKY_HOME` at a
temporary directory, and for the parts that need a real client attaches to
itself from a second server on `stickyouter`. Without tmux installed those
tests skip rather than fail.

| file | what it covers |
|---|---|
| `test_placement.py` | `place_note` and `resolve`: exact, fuzzy, landmark, the drift guard, prompt-box detection |
| `test_rendering.py` | `build_frame`: the map, the band, the cursor, strike-through, `render_commit` |
| `test_cli.py` | flag splitting, `--help` staying ours, the placeholder regex, the generated config, the agent profiles, the reopen picker |
| `test_integration.py` | capture, placement, commit, uncommit, local stores, the bracketed paste, the live `copy-pipe` binding |
| `test_session.py` | `start`, `fork` and its separate note store, the tall window, a tab on another agent, and reopening a remembered one |

Lint with `ruff check .`. There is no `ruff format`: the source is
hand-wrapped with aligned trailing comments that the formatter flattens.

## Releasing

There is no build script; `pyproject.toml` is the whole definition and the
build backend does the rest.

```sh
python3 -m build        # writes dist/*.whl and dist/*.tar.gz
```

The wheel is pure Python with no dependencies, so one wheel serves every
platform and version the metadata claims. To check a build rather than trust
it, install it somewhere clean:

```sh
python3 -m venv /tmp/check && /tmp/check/bin/pip install dist/*.whl
/tmp/check/bin/sticky-chat --version
/tmp/check/bin/sticky --version         # both console scripts, one program
```

To publish, bump `__version__` in `src/sticky_chat/__init__.py` - hatchling
reads it from there, so nothing else needs editing - then tag it:

```sh
git commit -am "Release 0.2.0" && git tag v0.2.0 && git push --tags
```

The tag triggers `.github/workflows/release.yml`, which builds and uploads
through PyPI trusted publishing: the workflow's OIDC token is the
credential, so there is no token to store or rotate. **This only works once
the PyPI project names this repository and workflow as a trusted
publisher**, which has to be done by hand for the first release.

## How a note stays attached

A note is a JSON record. Besides `id`, `status`, `note` and `quote` it
stores:

| field | what it holds |
|---|---|
| `rows` | the full pane rows the selection sits on, not just the selected characters |
| `sx`, `ex`, `partial` | the column range, and whether the quote is less than the rows |
| `before`, `after` | `CONTEXT_ROWS` (2) rows either side |
| `landmark` | the nearest structural line above, and its offset |
| `abs_line` | where it was last drawn, in absolute pane lines |
| `anchor_abs` | where it was last matched *exactly* |
| `span` | how many rows it covers |

`find_landmark` walks up to `LANDMARK_WINDOW` (40) rows back looking first
for a line matching `GLYPH_LANDMARK` — Claude's tool headers and prompt
markers, `^\s*[>●⏺✦✻*]\s+\S` — and failing that for the nearest line of
three characters or more that starts hard against column zero, since output
is normally indented.

`note_candidates` then offers every plausible row for one note, best first,
in three tiers:

- **exact**: the visible rows equal `rows`, and at least 75% of the
  comparable context rows match as well.
- **approximate**: `SequenceMatcher` over the joined rows scores at least
  `FUZZY_THRESHOLD` (0.8). Only tried when the quote has at least
  `MIN_FUZZY_CHARS` (8) non-space characters, so a short fragment cannot
  drag a note somewhere by accident.
- **landmark**: the landmark line is on screen; the note goes at its
  recorded offset below it.

Within a tier the row nearest to where the note was last seen wins.

`resolve` places every note against the others rather than one at a time.
Exact matches are handed out first and take ownership of the rows they land
on, so a note that only resembles that text is not drawn on top of one that
demonstrably belongs there. Then the rest are placed, skipping owned rows,
and refusing an approximate match that lands more than `FUZZY_DRIFT` (6)
rows from `anchor_abs`. Absolute line numbers do not change as output is
appended — only a repaint moves text, and never far — so a candidate far
from the anchor is similar-looking output somewhere else, not the same
text. Scrolling away from a note's text therefore lists it above the rule
rather than re-attaching it to a lookalike.

A placement pass updates `abs_line`; only an exact match updates
`anchor_abs`. Notes with no candidate are reported `offscreen` and nothing
more: the sidebar lists every one of them in the band above, in
`history_order`. `sticky-chat place --pane %N` prints a pass as JSON.

`pane_view` reads `#{history_size}`, `#{pane_height}` and
`#{scroll_position}` in one format, captures the visible rows, then reads
the same format again; if the pane moved between the two, the pass is
retried, up to three times. Otherwise a scroll landing between the two
round trips would shift every note by however many rows moved.

## The sidebar loop

`cmd_sidebar` is the program running in the right-hand pane. Nothing in it
is on a clock: it sits in `select` and is told when to look. The one
exception is bounded and rare - a tab whose agent chose its own conversation
id looks for it every `DISCOVER_EVERY` for the first minute of the tab's
life, because no hook can say "the transcript has been written now"; see
[Learning the id an agent chose](#learning-the-id-an-agent-chose).

| what changed | what tells it |
|---|---|
| Claude printed | `pane-activity` sends one `\0` byte to the pane beside it, and the pass that follows compares the screen |
| a note was written | `nudge` sends `SIGUSR1` to `@sticky_sidebar_pid` |
| copy mode entered or left | `pane-mode-changed`, the same signal |
| the room changed | `client-resized`, `after-select-window` → `cmd_fit`, which signals every sidebar it resizes |
| Claude ended | `pane-exited` → `cmd_sweep` closes the sidebar outright |
| you pressed a key | the key itself |

`sticky log <file>` records what each sidebar decided and the diff behind
it. A tab that marks itself unread when nothing happened can only be caught
in the act - the answer is always "what changed on screen", and the screen
has moved on by the time anybody thinks to ask - so the log carries the
rows, the pane's size, and a line of its own when a pass arrives long after
the one before it, which is what a machine waking from sleep looks like
from in here. The switch is a global option read out of the per-pass query
that runs anyway: nothing is asked for while it is off, and turning it on
does not want a reload, which matters when the thing worth catching happens
once a day.

A wake is a reason to go and look, and nothing more. tmux fires
`pane-activity` for every byte an agent writes, and an agent redrawing
its own input box writes a great many that leave the screen exactly as
it was - measured against `next-3.8`, a script redrawing one identical
line fired the hook as often as one printing new ones. Taken as output,
each of those starts the `DONE_QUIET` clock, so a backgrounded tab marks
itself finished, the next redraw clears the mark, the one after sets it
again, and the mark stops meaning anything. So what `printed_at` follows
is the text of the pane, compared against the last pass. It costs
nothing: the capture had to be taken anyway to place the notes. It also
makes the mark work where there is no `pane-activity` at all, since the
poll compares the same way.

`SIDEBAR_IDLE` (30 s) is the timeout on that `select` — not a heartbeat,
nothing is expected to arrive on it, a seatbelt so that a wake which never
comes leaves the pane stale for half a minute rather than for ever.

**Only where tmux can wake it.** `pane-activity` is on master and in no
release, so on tmux 3.7 `install_hooks` fails, `@sticky_wake` is `0`, and
the loop uses `SIDEBAR_TICK` (0.5 s) instead: a poll, as before. Everything
below about being woken describes the tmux this was written on
(`next-3.8`). On a released tmux the sidebar is correct but busier, and
`SIDEBAR_BUSY` (0.5 s, the cap on how often notes are placed) and
`SIDEBAR_FROZEN_TICK` (2 s, while you are scrolled back through the note
history) are what bound the cost.

A wake schedules one more pass `SIDEBAR_SETTLE` (0.3 s) later, with
`last_sig` cleared so it redraws whether the frame changed or not. That
trailing pass is not decoration. A frame is computed from a capture of
Claude's pane, and a capture taken mid-burst is a photograph of a repaint
in progress: the placements in it can be wrong, and the frame it produces
gets cached in `last_sig`, so an identical frame computed later would not
be drawn. The settle pass is what looks again once the screen has stopped
moving. With a heartbeat there was always another pass along shortly; with
nothing on a clock this is the only one.

The pid is published as the `@sticky_sidebar_pid` pane option on both panes
so either side can wake it. Measured: a note edit reaches the screen in
23 ms instead of 540 ms, new output redraws in about 340 ms (the immediate
pass, then the settle), and an idle sidebar uses no measurable CPU at all —
that last one on master tmux; on 3.7 it is the half-second poll's cost.

### What a pass may cost

The heartbeat is cheap and what it triggers is not, so both have a budget.

A tmux call costs the process it starts and almost nothing else — a capture
of fifty rows and a one-word question both take about 4 ms — so questions
travel together: `Tmux.many` puts several commands in one invocation,
`formats` asks several panes at once, and `capture_with` takes the capture
and the scroll check that follows it in the same breath. A pass makes two
invocations rather than five.

A pass costs three things, and profiling says which. On 87 notes against a
real pane: asking tmux for the screen 9.0 ms, placing the notes 1.5-7 ms,
drawing the frame 0.2 ms. Two thirds of it is tmux, and nearly all of that
is the process a call starts rather than the answer - so the loop asks its
three questions in one invocation, `VIEW_FORMAT` included, and hands the
answer to `placements` rather than letting it send a round trip of its own.

Most notes are nowhere near the screen, and the cheapest comparison is the
one not made. A note that has been placed exactly once carries `anchor_abs`,
and `resolve` refuses any *approximate* candidate more than `FUZZY_DRIFT`
from it - so when the whole visible window is further away than that, every
candidate the approximate pass could produce would be thrown out again.
Those notes skip it. Nothing is given up: the exact scan is a list compare
per row and still runs, so text that reappears somewhere else is still
found wherever it is. On a store of 88 notes against a screen made of the
text they quote, placing went from 70 ms to 1.5 ms.

An anchor belongs to a pane, though, so a tab that has just started has
none and every note is searched in full until it has been placed once -
about 7 ms a pass rather than 1.5. That is the price of not believing a row
counted in some other pane, and it buys itself back as the notes are
placed.

The rest of the cost was `note_candidates`, which compares every note against
every row it could sit on. `difflib.SequenceMatcher.ratio` is quadratic,
and with 57 notes on a 50-row screen a single pass took 640 ms — longer
than the tick, so the sidebar ran permanently one pass behind. It now
rejects on `real_quick_ratio` and `quick_ratio` first: both are documented
upper bounds on `ratio`, so a row they put under `FUZZY_THRESHOLD` cannot
reach it and skipping it cannot change the answer. Same placements, 20x
less work; a sidebar showing 60 notes against the text they quote costs
about 1.7% of a core.

There is no poll left where tmux can say so. What replaced it was
`pane-activity` — "run when there is new output in a pane" — which fires for the current window and
hands the right pane in both `#{pane_id}` and `#{hook_pane}`. tmux
coalesces: 250 writes produced 53 firings, one per burst.

The firing has to be free, or a burst of output would cost more than the
heartbeat did — `run-shell -b "kill -USR1 …"` would fork ten times a second
under load. So the hook sends a byte instead, and starts nothing:

```
set-hook -g pane-activity 'if -F "…" { send-keys -t + -H 00 }'
```

`-t +` is the other pane of the two, and it has to be written that way: a
target is not format-expanded, so `-t "#{@sticky_partner}"` addresses a
pane literally called `#{@sticky_partner}`. The guard checks
`#{window_panes}` is 2, since `+` only means "the sidebar" while the tab
has not been split further.

Format subscriptions were tried first and do not work on this tmux, which
is worth knowing before anyone tries again. The idea is right: tmux expands
a format itself, once a second, and tells you only when the value has
changed — the polling happens in the server, in process, and you are woken
only for something real. Two entry points, neither of which fired on
next-3.8:

- `set-hook -B name:what:format` installs a monitor hook. `show-hooks -B`
  lists the subscription afterwards, in every scope and argument form
  tried, and the hook never runs.
- `refresh-client -B name:what:format` is the same for a control-mode
  client, reported as `%subscription-changed`. A control client attaches
  fine and does emit `%output`, `%window-renamed` and the rest, but no
  `%subscription-changed` arrives for a format that demonstrably changed.

So the mechanism is the feature, not the syntax, and the backstop here is
`SIDEBAR_IDLE` instead. If a second opinion on "Claude printed" is ever
wanted, control mode's `%output` does work — at the cost of an extra
attached client, which matters because window size follows the smallest
one.

While the sidebar's own pane is in copy mode it does not redraw at all: a
repaint under a live selection makes the selection jump or vanish.

`draw` wraps each frame in DECSET 2026, so a terminal and a tmux that
support synchronized output (tmux 3.7 and later) never show a half-drawn
sidebar.

Each frame writes `sidebar-rows.json` — the pane id, and for every drawn
note its row, its id, the column of the `x` target and whether it is on
screen. `cmd_click` reads that file to turn a mouse position into a note.
A double click also produces a `MouseUp`, so a double click arrives as
jump, edit, jump; a `.last-edit` guard file drops the trailing jump.

`build_frame` draws in *pane* coordinates and takes `top`, the client's
`#{window_offset_y}`, as the first row the terminal actually shows, so in a
window taller than the client the band still sits at the top of the screen
rather than the top of the window.

There is no second band. `foot_lines` drew one at the foot for the notes
`resolve` had marked `where: "below"`, which bought one thing - the note
just past the bottom edge was the first you reached - and cost a guess
about which side of the screen an unplaceable note fell on, a `map_h`
distinct from `body_h`, a displacement pass for aligned notes whose row the
foot band had taken, and a circular settling loop because the band's size
depended on how many notes the guess had put in it. `band_window` now puts
everything you cannot see beside its own line into the one list, including
a note whose row is past the end of the map, and `room` is how it knows
where that end is.

## Which pane has the keyboard

`open_sidebar` sets `window-active-style` on the sidebar's own pane, and
that is the whole of it: tmux paints a pane's ground itself, empty rows
included, and that option applies exactly while the pane is the active one.
No focus tracking, nothing in the draw loop, and Claude's side is never
touched - the sidebar lights up rather than the transcript dimming.

Three things were tried before that one. `\x1b[K` does not carry the
background here, so painting rows from the frame left the empty ones bare.
Padding each row by hand painted them but overwrote the `[x]` button, which
is placed by the line itself. And a program in the pane *can* watch its own
focus - DECSET 1004, `\x1b[I` and `\x1b[O` arrive on stdin and `read_key`
can name them - but it needs its starting state from tmux, because focus is
reported when it changes and no change is coming for focus a pane never
had. All of that is unnecessary for a background; keep it in mind if some
element of the frame ever needs to change with focus, which the style
cannot do.

Note that `select-pane -P` sets a pane style too, and also *selects* the
pane, which is not what a sidebar reporting on itself wants.

## Where a prompt lives

All three prompts - the note text, the project for a new tab, and the list
of tabs `C-g o` offers to reopen - run in a **floating pane**, made with
`new-pane`, not in a `display-popup`. They look the same, but a popup is not
a pane, and that difference is the whole reason:

`popup_key_cb` in tmux's `popup.c` is handed every key and mouse event while
a popup is up, and for a mouse event outside the popup's rectangle it
returns 0 - consumed. No binding runs, no hook fires, and the popup's own
program is never told. Clicking away from a popup is invisible to
everything. I checked this three ways before believing it: a
`MouseDown1Pane` binding logging zero firings, a program in a popup with
mouse reporting on seeing clicks inside and nothing outside, and finally the
source.

A floating pane is a pane. Clicking off it is an ordinary change of active
pane, `window-pane-changed` fires, and `cmd_sweep` closes any pane marked
`@sticky_role=note` that is not the active one. Closing it sends SIGHUP to
the prompt, and `prompt_line`'s `on_hangup` saves whatever had been typed -
so "click outside to finish" is three lines of hook and a role option.

`window-pane-changed` fires on every click that moves focus, and starting
sticky to find nothing costs 37 ms, so the hook is guarded on
`#{!=:#{window_panes},2}`: a sticky window is two panes, and three while a
prompt is up. The click that closes a prompt is also on its way to
`cmd_click`, which is why `dismissing` exists - one click should do one
thing, and reaching for the nearest place to click is not the same as
asking to strike a note out. It asks twice because the answer comes from
two directions: the prompt may still be there, or the sweep may have got to
it first and left the time behind in `@sticky_dismissed`.

`C-s` and `Alt-Enter` in the prompt save the note and run `commit`, which
is `s` in the sidebar without the trip through it. Those two keys because
those two are the ones that arrive: raw mode makes `C-s` a byte rather than
flow control, and `Alt-Enter` comes through as an escape and a return.
`Shift-Enter` and `C-Enter` are both plain `\r` at the pane, whatever
`extended-keys` says - measured, not assumed.

Two things follow from it being a pane rather than an overlay:

- `new-pane` does not block, where `display-popup -E` did. Whatever used to
  happen after the popup returned - telling the sidebar, handing focus to it
  - happens in `cmd_note` now, which is the thing that knows when it is done.
- the window has three panes while a note is being typed, and the
  `pane-activity` wake is guarded on a window of two, so the sidebar holds
  still until the prompt closes. That is the freeze `holding` used to do,
  for free and without a freeze.

Floating panes are tmux 3.7 and later, which is why that is the version the
README asks for. tmux master has `new-pane -O -C`, a modal pane that closes
itself when clicked outside - the same behaviour with none of our hook - but
it was merged three days before this was written and no release has it yet.

## Asking on the command line too

A tab is three decisions - where, what, and how much of the disk it can
reach - and `sticky-chat start` used to make two of them in silence: the
agent was `DEFAULT_AGENT`, which is claude, whatever else the machine had
installed, and the fence was whatever `default_fence` said. The new-tab
prompt asked about both, so the command line asks through the same code
rather than through a second prompt that would drift from it.

`ask_project` gained three parameters, each saying "this one is already
answered": `ask_where=False` means `given` is the project, `agent` is what
`--agent` said, `fence` is what `--sandbox` said. An answered line is
printed by `said_line` where it would have been asked, dimmed, so the block
reads as the same three lines either way - which is what makes it obvious
that the line being asked is the one you did not pass. The agent line itself
moved into `ask_agent`, because two callers now ask it.

`start_asks(args, tty)` is the gate, and it is a function of its own so the
cases that must *not* prompt can be asserted:

- no tty: `prompt_line` needs a terminal to go raw on, and this is the path
  a key binding takes through `run-shell`, a login item takes at boot and a
  script takes anywhere. The answers are the ones `start` always used.
- `--agent` and `--sandbox` together: nothing left to ask. Either one alone
  still leaves the other line.
- `--agent-cmd`: a more specific answer than a profile name.
- `--no-ask`: a terminal is there and the questions are not wanted.
- `--ask-here`: ask, and ask about the project as well. It is what the
  floating prompt runs in its own pane.

One thing to keep in mind when touching `cmd_start`: the answer is only
written back to `args.agent` when it differs from `here` - the agent of the
tab this was opened from, or claude. Assigning it unconditionally reads
downstream as "`--agent` was given", and that is exactly what stops a new
tab inheriting the command line of the tab it was opened beside.

And `ask_project` returns three values on every path. It used to return two
on a cancel at the project line, which unpacked into `ValueError` at the
caller rather than into a tab that was not opened - a bug that survived
because nothing had cancelled there yet.

## Knowing that Claude is still talking

Scrolled back, the view is anchored to the text, not to the bottom: the line
you are reading stays under your eyes while output piles up behind it. That
is the right behaviour and it hides something - `#{scroll_position}` does
*not* grow as those lines arrive (measured: 6, still 6, while the history
went 20 to 58), so nothing tmux reports says a reply has been printing.

The sidebar is the only thing that can work it out. It reads
`#{pane_in_mode}` for the Claude pane in the invocation it was already
making, remembers the history size at the moment reading began, and puts the
difference in the `@sticky_new` window option, which `status-right` reads
back. The status line rather than the sidebar's own footer, because that is
the bottom of the window you are looking at rather than the foot of the pane
beside it - and it is drawn already, so the count costs no room. tmux redraws
the status on its own slow clock, so `refresh-client -S` asks it to look;
both calls happen only when the number changes.

The wording grows and shrinks with the room: `#{client_width}` less twelve
columns a tab, and above ninety-five it says "new output rows below" rather
than "below". Note that `#{>:100,90}` is *false* - those comparisons are on
text - so the width test is `#{e|>:}`, the arithmetic one. And when the tabs
will not fit, tmux truncates the window list rather than `status-right`, so
the count never disappears; shrinking it is a courtesy to the tab list, not
a way of saving the count. Note that `capture-pane` shows a pane's *screen*
rather than the copy-mode view, so it is no use for checking any of this -
capture the attached client instead, which renders what you are looking at.

The count is written with colour, which is what made `truncate` measure
lines by their bytes rather than their width and cut the footer in half.
It now skips escape sequences when counting and never cuts one in two.

## Typing out of a scroll

Reading Claude's output means scrolling, and scrolling means copy mode,
where every letter is a motion - so the first thing you type after reading
goes nowhere at all until you know to press `q`. `typing_keys` generates a
binding for every printable character that leaves the mode and delivers the
key: `send -X cancel ; send-keys`, where `send-keys` with no argument
resends whatever was pressed, so one shape does for all of them.

Three things about it are not obvious. Both `copy-mode` and `copy-mode-vi`
get every binding: the generated config sets `mode-keys vi`, but a
`user.conf` can put it back to emacs, and only one of the two tables is
live at a time. The `Any` key does not work here - the manual says
it runs for keys with no binding of their own, but nothing fires in a mode
table, so the keys have to be named. And they are single-quoted, because
tmux expands a leading `~` inside double quotes: `bind -T copy-mode "~"`
binds your home directory, and reports it only when the file is sourced, by
which point the rest of the file is lost.

`RESERVED_IN_COPY_MODE` is what stays behind: `N` takes a note, `y` copies,
`q` leaves, `v` starts a selection. Everything that is not a printable
character is untouched, so the arrows, the page keys, the wheel and the
control keys that search all still work.

## The generated tmux config

`write_config` substitutes five placeholders into `CONFIG_TEMPLATE` and
writes `~/.sticky/tmux.conf`: `@BIN@` the absolute path to the script,
`@HOME@` the state directory, `@CLIP@` the clipboard helper found on this
machine. The file is regenerated on every `start` and every `reload`, which
is why user settings belong in `~/.sticky/user.conf`; the template sources
that last, so anything in it wins.

The wiring between panes is carried in pane options rather than in any
state of sticky's own, so every subcommand can rediscover its context from
a pane id alone:

| option | meaning |
|---|---|
| `@sticky_role` | `claude`, `sidebar`, or `note` for a prompt |
| `@sticky_partner` | the other pane's id; for a prompt, the Claude pane |
| `@sticky_project` | the project directory |
| `@sticky_width` | the width the sidebar was opened at |
| `@sticky_store` | the note directory: this conversation's, not the project's |
| `@sticky_session` | the conversation id, or a `tab-` key for a bare `--continue` |
| `@sticky_agent_cmd` | the command line the tab was started with |
| `@sticky_agent` | which agent profile the tab was started on |
| `@sticky_sidebar_pid` | the sidebar process, for `SIGUSR1` |
| `@sticky_virtual_rows` | window option: the height asked for |
| `@sticky_new` | window option: rows printed while you read, for the status line |
| `@sticky_wake` | global: whether this tmux can say when Claude printed |
| `@sticky_dismissed` | global: when a click last closed a prompt |
| `@sticky_focus_style` | global, yours to set: the ground under a focused sidebar |

Bindings:

- `N` in both copy-mode tables: `copy-pipe-no-clear` into
  `sticky-chat add`, then `stop-selection`. No-clear keeps copy mode and
  the highlight, so a note taken while scrolled back leaves you where you
  were reading; `stop-selection` finishes the selection off so the mouse
  stops dragging it about. `cmd_add` drops out of copy mode itself, but
  only when the pane was at the bottom.
- `MouseDragEnd1Pane` in both copy-mode tables: the same, guarded by
  `#{==:#{@sticky_role},claude}`; over any other pane it is a plain
  `copy-pipe-no-clear`, which fills tmux's buffer and leaves the selection
  standing.
- `y` in both copy-mode tables: `copy-pipe-no-clear` into `@CLIP@`.
- `MouseUp1Pane` and `DoubleClick1Pane` in the root table: `sticky-chat
  click` when the pane is the sidebar. These replace tmux's defaults and
  have no else branch, so a double click over Claude no longer selects a
  word.
- `WheelUpPane` / `WheelDownPane` in the root table: send `C-y` / `C-e` to
  the sidebar so it pages its own list; anywhere else, tmux's own default
  behaviour, reproduced verbatim.
- Prefix keys: `s`/`S` commit, `u`/`U` uncommit, `r`/`R` reload, `F` fork,
  `L` list, `Q` quit, `c`/`t`/`C` a new tab, `o` reopen a remembered one.
  The ones that would otherwise
  print pass `--quiet`, because tmux shows a `run-shell` command's stdout
  inside the pane and anything printed lands on top of Claude — `L` is the
  exception, since printing into the pane is the whole of what it does.
- The new-tab and reopen keys go through `run-shell`, which is the thing
  that expands the `#{}` in what it runs. Name the prompt in the config
  instead and sticky is handed the literal string `#{socket_path}`.
  `cmd_start --ask` opens the prompt itself, from Python, where the values
  are real; inside it `--ask-here` is what actually asks. `cmd_reopen --ask`
  is the same two steps with no second flag: the prompt runs a plain
  `reopen`, because picking a tab is the only thing that subcommand does and
  a marker saying "really ask this time" would mark nothing.

Hooks:

- `client-resized`, `client-attached`, `after-select-window` run
  `sticky-chat fit`.
- `pane-mode-changed` sends `SIGUSR1` to `@sticky_sidebar_pid` and runs
  `fit` as well, so the viewport pin is reconsidered the moment copy mode
  is entered or left.
- `pane-activity` sends the sidebar its wake byte. This is the only thing
  that tells it Claude has printed, so it is the one hook the sidebar
  cannot do without.
- `window-pane-changed` runs `sweep` too, which is what closes a note
  prompt you have clicked away from.
- `pane-exited` runs `sticky-chat sweep`, which closes any sidebar whose
  partner has gone: a tab is the two panes together, so Claude ending ends
  the tab. Note that `#{pane_id}` inside a hook is whatever is active, not
  what died — the dead pane is `#{hook_pane}` — and it is destroyed by the
  time the hook runs, so `cmd_sweep` asks the sidebars which of them lost a
  partner rather than asking the partner about itself. The sidebar's own
  check on the heartbeat stays as the backstop, since it rides along in a
  call the loop makes anyway.

`cmd_fit` resizes every sidebar back to its `@sticky_width`, skipping
zoomed windows, then calls `fit_windows` and `pin_clients`.

`set -as terminal-overrides ",*:RGB"` is not cosmetic: Claude assumes
24-bit colour whenever `$TMUX` is set, and without the override tmux
quantises it to 256.

That override has a cost from tmux 3.8 on, which draws its own chrome — the
selection, popups, borders, the message line, two dozen default styles in
all — in theme colours that resolve to 24-bit values. A terminal that cannot
draw them reads the sequence as a faint attribute and loses the colour, so a
selection goes grey instead of yellow. `set -sq theme terminal` puts that
chrome back on the ANSI palette every terminal has, which is the user's own
besides; `-q` because tmux before 3.8 has no such option and would otherwise
say so on every start.

3.8 also changed what happens when you ask about a target that is not there:
`display-message -p -t %17 '#{pane_id}'` used to fail for a pane that had
gone, and now succeeds and prints nothing. Anything that read only the exit
status therefore answered "still there" for ever - which is why
`Tmux.pane_exists` compares the id that comes back rather than trusting
the status, and why `resolve_project` treats an empty
`#{pane_current_path}` as no answer. `has-session` still fails properly, so `server_running` is fine
as it stands.

`cmd_add --auto` suppresses a note when the selection reaches into the
prompt box (`in_prompt_box`, `PROMPT_ROWS` = 2 rows above the cursor, for
the box's top border and the gap above it), so a drag over your own
half-written message is taken as a plain copy. Both `MouseDragEnd1Pane`
bindings pass it; the keyboard's `N` does not, so the keyboard always makes
a note.

## Middle-click

tmux binds `MouseDown2Pane` itself, and its condition is
`#{||:#{pane_in_mode},#{mouse_any_flag}}` - forward the click whenever the
pane is in a mode. Sticky leaves the pane *in copy mode* after a selection
on purpose: `copy-pipe-no-clear` and `stop-selection` rather than a cancel,
so what you marked stays lit. The two together meant the one gesture people
expect to follow a selection was the one a selection switched off, and
marking text then middle-clicking did nothing at all.

So it is bound in both copy-mode tables, with `pane_in_mode` out of the
condition and `send -X cancel` before the paste - the same bargain as a
printable key typed while scrolled back, where the keystroke leaves copy
mode and lands at the prompt. `alternate_on` and `mouse_any_flag` still
forward, as the wheel bindings do. The root-table binding adds one thing
tmux's has not: the sidebar is never pasted into, because every character
there is a command.

What this is *not* is the X11 PRIMARY selection. Under tmux the drag belongs
to tmux, so the terminal never makes a PRIMARY selection, and what
middle-click pastes is the tmux buffer that `copy-pipe` fills on every
selection - verified: `buffer0: 16 bytes: "SELECT-THIS-LINE"`. That makes the
habit work within sticky on any platform, including macOS where there is no
PRIMARY, and leaves cross-application middle-click (mark in a browser, paste
here) unsupported: that would need `xclip -o -selection primary` on the way
in and `xclip -selection primary` on the way out, both Linux-only.

## Why the keys are what they are

The prefix is `C-g` because Claude Code uses `C-b` itself, and a prefix
that Claude also wants would be unusable. This applies only inside the
sticky server.

`s`, `u`, `r`, `c` and `t` are lower case because they are pressed often.
They cost tmux's own `choose-tree`, `refresh-client`, `new-window` and
`clock-mode` on those letters, which is a fair trade inside a server that
only ever runs this one layout; `S`, `U` and `R` stay as shifted aliases
for anyone whose fingers expect them.

`o` for open costs tmux's `select-pane -t :.+`, which cycles the panes of a
window. Cheap here: a sticky window is two panes, and `C-g ;` and the arrow
keys both still move between them - and the mouse does, which is how anyone
in a two-pane layout actually switches.

Two keys go the other way. `C-g F` forks, so that `C-g f` keeps tmux's
find-window, and `C-g L` lists notes, so that `C-g l` keeps last-window.
`F` keeps its case inside the sidebar too, so the key is the same wherever
you press it.

`a` and `A` carry a tab on, and `B` and `b` box and unbox the one you are in;
none of the four costs anything, because none is bound in tmux's default
prefix table. Capital for the fence, small for
taking it off, which is the same way round as every other pair here.

`N` in copy mode costs vi's "previous search match".

The sidebar runs in cbreak with `ISIG` still on, so `C-c` would raise
`SIGINT` and end the pane — far too easy to hit by accident in there. It is
ignored outright, and `q` is the close key.

The status bar sets `bg=default,fg=default` rather than tmux's green, so it
borrows the terminal's own colours and stays readable in a light or a dark
scheme; key names are told apart by weight instead. tmux 3.6 and later can
tell whether the terminal is light or dark (`#{client_theme}`, plus the
`client-light-theme` and `client-dark-theme` hooks), so a conditional style
is possible in `user.conf` there.

## A window taller than the terminal

Claude's default renderer repaints the bottom region of its frame in place.
When that region is taller than the terminal, the cursor-up cannot reach
above row 0, so the repaint runs off the top and eats what was printed
before — which is why a long table appears to swallow the lines above it.
It cannot be fixed from outside, because a VT cursor only addresses visible
rows. More rows is the mitigation.

So a window can be made taller than the terminal — `DEFAULT_VIRTUAL_ROWS`
(200) when the height is not spelled out: `window-size manual`, then
`resize-window -y` to the larger of the requested height and the client's
area. tmux pans a viewport over it, Claude's pty reports the taller size,
and its repaint has room. The
requested height is remembered as `@sticky_virtual_rows`, and the status
line shows `[+N rows]` through `#{?window_bigger,…}`.

`prime_rows` prepends an `awk` loop printing that many blank lines before
`exec`ing Claude, because a pane draws from its top row down: without it
the first screenful would sit above the viewport and you would be looking
at empty rows.

`fit_windows` re-applies the height on every `fit`. It is a floor rather
than a fixed size — a window shorter than the client is drawn in the corner
with dead space around it — so the height used is
`max(@sticky_virtual_rows, client_area)`.

`pin_clients` holds the viewport at the bottom. Left alone, tmux pans to
keep the active pane's cursor in view and drops to the top of the window
whenever that cursor is hidden, which is exactly what Claude does while it
repaints, so the text jumps away under you. `refresh-client -D 1000` pushes
the viewport to the bottom and keeps it there. Copy mode is the one time
the cursor is worth following, because that is you moving it, so for a
client in copy mode on a Claude pane the pin comes off with
`refresh-client -c`, which returns to tracking the cursor.

`window-size manual` freezes the width as well as the height, so
`fit_windows` holds both against the client; without that a window keeps
whatever width it was born with and the terminal draws dead space beside it.

Only a window bigger than its client is panned, which is why an overlay
misbehaved here and nowhere else: opening one clears the one before it, and
`refresh-client` redraws the client underneath. There used to be a freeze
for that — `holding()`, `frozen()` and an `@sticky_freeze` pane option —
and it is gone. The prompt is a floating pane now rather than a popup, so
there is no overlay to lose: see *Where a prompt lives*. If a
`--virtual-rows` tab ever paints over one, the history is in the commits,
not in the source.

None of this happens unless it is asked for. `default_virtual_rows()`
returns 0 unless `STICKY_VIRTUAL_ROWS` says otherwise, so a tab is tall
only with `--virtual-rows N` or the `C-g C` binding that passes it — a
panned window still costs a pane that paints over popups and a viewport
that moves under a repaint, and that trade is the user's to make, per tab.
A fork inherits the source tab's height, or its notes would sit at a
different offset from the ones they were copied from; so does a tab that
`resume` puts back, from the `virtual_rows` in its record.

## The clipboard

Inside tmux the mouse belongs to tmux, so a drag makes a *tmux* selection:
the highlight is drawn by tmux into the pane, and the terminal has no
selection of its own for its copy shortcut to act on.

tmux's own bridge is OSC 52, an escape sequence asking the terminal to set
the system clipboard, governed by `set-clipboard` (default `external`) and
gated on an `Ms` terminfo entry for the outer terminal. iTerm2, Ghostty,
kitty and WezTerm honour the sequence; macOS Terminal.app does not. Test a
terminal with:

```sh
printf 'hello-osc52' | base64 | { read -r b; printf '\033]52;c;%s\a' "$b"; }
pbpaste        # or wl-paste / xclip -o
```

If the clipboard changed, `set -g set-clipboard on` in `~/.sticky/user.conf`
also lets applications inside tmux set tmux's buffers. If the escape
sequence printed as visible text, the terminal ignores it.

sticky-chat does not depend on any of that. It sets no `set-clipboard`
value, and the two paths it does control go through a local helper instead:
`clipboard_command` picks `pbcopy` on macOS, `wl-copy` when
`WAYLAND_DISPLAY` is set, then `xclip`, then `xsel`. That command is baked
into the config as `@CLIP@` for the `y` binding, and called directly by
`to_clipboard` for the popup's `Ctrl-C`. With none of them installed
`@CLIP@` becomes `true` and `y` fills only tmux's paste buffer.

Terminals also let you hold a modifier while dragging to bypass mouse
reporting and make the terminal's own selection, which its copy shortcut
can then act on. iTerm2 uses Option; Terminal.app has no reliable
equivalent.

Trying another terminal costs nothing: the tmux server is a daemon, so
running `sticky-chat` from the new one attaches to the session that is
already there — same Claude, same notes, nothing restarted.

## Claude Code's two renderers

`/tui default` is the classic main-screen renderer. Finished messages are
printed once into normal scrollback; the streaming message and the prompt
box are a dynamic region repainted in place. This is the one sticky-chat
is built for: tmux's history then holds exactly what the terminal's
scrollback would.

`/tui fullscreen` keeps its transcript in its own alternate screen with
virtualised scrollback. `capture-pane` without `-a` reads the live screen,
so the matching loop works there unchanged, but the sidebar can only see
what is on screen and absolute line numbers mean nothing. Notes still work;
they are still listed when out of Claude's own viewport.

## Which agent is in the pane

Nothing in the placing, the sidebar or the store cares which agent is
running - but four things do, and they all live in `agents.py` as one frozen
`Agent` record per agent:

| field | what it settles |
|---|---|
| `command`, `label`, `short`, `exit_hint` | what to run, and how the sidebar names it |
| `no_menu_args` | arguments added unless `--menus`; Claude's `--disallowedTools AskUserQuestion` |
| `env` | what the pane is told about the tmux around it |
| `session_flag`, `resume_flags`, `continue_flags`, `fork_flags` | how a tab is given a conversation, asked for it again, and branched |
| `words_first` | where those words go on the line: last, or straight after the program name |
| `transcript_glob`, `session_keys` | where the agent writes down what it called the conversation, for the ids it never lets us choose |
| `glyph_landmark`, `paste_placeholder`, `prompt_rows`, `prompt_box_rows` | the shape of the output the placer reads |
| `tested` | whether anybody has actually run it |

The four session fields are separate because each is used on its own, and
`can_resume`, `can_fork` and `names_sessions` are read off them. An agent
with none of them still works - notes are placed, sent and drawn the same way
- it just cannot promise a tab comes back as the same conversation, so a
feature that needs one **declines rather than guesses**: `C-g F` on an agent
with no branch command says so and opens nothing, and `resume` puts the tab
and its notes back on a fresh conversation and prints which of the two you
are getting. Nothing ever writes a flag the profile does not have.

`can_fork` asks only whether the conversation can be branched. Naming what
the branch made is a separate question: an agent that picks its own id gets a
fork all the same, remembered under a `tab-` key of ours with the carried
notes under it and `continued` set in the record, which is exactly how a tab
started with a bare `--continue` is handled. What is remembered for such a
fork is the tab *without* the branch words, because `resume` re-runs what it
finds and `codex fork --last` at every restart would cut a fresh copy each
time; Claude's line is kept whole, since `resume_command` drops the branch
words from it and asks for the id instead.

`words_first` is where the session words go. Claude spells them as flags and
does not mind where they sit, so they go last, after whatever else the tab
was started with; codex spells the same jobs as subcommands (`codex resume
--last`, `codex fork --last`), which stop being subcommands the moment
anything else is in front of them. `with_words` in `store.py` is the one
place that settles it, and all three composers - `cmd_start`'s session flag,
`cmd_fork`, `resume_command` - go through it, so claude's lines come out
byte for byte as before.

`--agent NAME` on `start` and `new` picks one, `claude` is the default and is
exactly what the program did before profiles existed, and the choice is
recorded on the pane as `@sticky_agent` and in the window record, so fork,
resume and the sidebar read back the profile the tab was started on. A tab
opened from a running one inherits it. The command to run is `--agent-cmd`,
one spelling only - `--claude-cmd` is gone, and the pane option is
`@sticky_agent_cmd` - because the line may not be starting Claude at all.
`placement.py` keeps `GLYPH_LANDMARK`, `PROMPT_ROWS`, `PROMPT_BOX_ROWS` and
`PASTE_PLACEHOLDER` as module names - they are the default profile's values -
and `find_landmark` and `in_prompt_box` take a profile when the caller has
one.

`sticky <agent> [dir]` is the short spelling: when the first word is a known
agent name **and is not a path that exists**, it is read as `start --agent
<name>`. The path is looked at first, so a directory really called `claude`
goes on meaning what it meant before. Everything else on the line is
unchanged, including `--` for the agent's own arguments.

Four profiles today. `claude` is the default. `generic` is the honest
fallback for anything that prints a transcript: you name the command with
`--agent-cmd`, and it claims no session flags, no environment, no default
arguments and no paste folding - a second paste into an agent that never
folded would send the block twice - while keeping the conservative output
heuristics, which are a guess about a terminal frame rather than about
Claude. **`gemini`, `codex` and `agy` were all tried end to end and pass.**
A profile that has not been arrives `tested=False` with a `caveat` saying
which part is unproven, which `sticky-chat` prints when you select it and
marks in `--help`; it loses both when somebody has taken a tab through
rather than read the flags and hoped.

Gemini CLI 0.46.0, 2026-09-08: the tab started, the transcript was on disk
before the first prompt was answered, `discover_session` had the id within
seconds, `commit` put the note in Gemini's own input box, and after a
`kill-server` `resume` relaunched it as `gemini --resume <uuid>` and the
earlier exchange was back on screen. Resuming writes a *second* transcript
file carrying the same id, which is why discovery keys on the id in the
header rather than on one file per conversation. Its answers are marked
`✦` and its finished tools `✓`, so the profile carries a glyph set of its
own; the info banners are deliberately not in it.

Antigravity CLI 1.1.27, 2026-09-09, the same five steps and the same
result - it updated itself to 1.1.28 between the first tab and the resume
and carried on regardless. Where it writes a conversation is the one
surprise: `~/.gemini/antigravity-cli/conversation_summaries.db` has an id
column *and* a workspace column, which would have made it the best source
of the three, but on a Google AI Pro account it stays empty - the summaries
live server-side. What is on disk is one sqlite file per conversation,
`conversations/<id>.db`, so the id is the file's name and nothing inside is
ever opened. It marks a tool `●` and a thought `▸`. There is no fork
flag, though `parent_conversation_id` in that empty table says it can, so
one may yet appear.

Both of them can reopen the conversation this project was last having -
`gemini --resume` with nothing after it, `codex resume --last`, whose
listing the documented `--all` flag ("beyond current working directory
filter") says is directory-filtered by default - and that is `continue_flags`.
Both can also be asked for one conversation by id (`gemini --resume <uuid>`,
`codex resume <uuid|name>`), which is `resume_flags`, and neither can be
*told* an id when a session starts - so the id is theirs to choose and sticky
has to learn it afterwards. That is what the next section is about. Only
codex documents a branch command, so only codex forks.

## Learning the id an agent chose

Claude Code takes `--session-id <uuid>`, so sticky picks the id, and knows it
before the pane exists. Gemini and codex have id-based resume but no way to
be handed an id at the start: the id is theirs to choose, and until something
reads it back, a tab on either resumed as a fresh conversation wearing the
old tab's notes.

**And the id we chose stops being the id.** `--resume <id>` in Claude Code
does not write on at the end of the record it was given: it copies what was
said into a file of its own with a new id, and the file we named is never
touched again. So a tab reopened once was reading a transcript that stopped
at the moment it was last restarted - which meant the limit notice was read
from a dead file, and reopening the tab again resumed from the state it was
in at the *first* reopen, losing everything since. One tab on this machine
was holding an id whose transcript had not been written for a week.

The link is in what was copied. A resumed conversation's early records are
the old ones, and they keep the `session_id` they were written under, so the
continuation is the file in this project's directory that carries *our* id
and is not ours: `continued_session`. Not a glob, deliberately - three tabs
on one project write into one directory, and "the newest file" hands this tab
the conversation next door. Where several match, because the same
conversation was resumed in two tabs, the one made after this tab started is
this tab's; the clock used is the older of birth time and mtime, since a
filesystem may keep no birth time and a copy is born today wearing the age of
what it came from. `forks_on_resume` on the profile is what turns this on,
and it makes `can_discover` true for a profile that names its own sessions -
the one case where both are true at once.

Because the question is exact rather than a guess at the newest file, it may
be asked at any age: a sidebar started by `reload` hunts for a minute from
*its* own start as well as the tab's, which is how a tab that was already
running when this arrived ever learns the id it has really been using.

All three write the conversation as a JSONL file whose **first line is a
header carrying the id**, which is the whole mechanism. One rule per profile:
the newest file matching `transcript_glob` under `$HOME` that was modified
after this tab launched, and the id in that file's first line - tried as
`session_keys` (`sessionId`, `session_id`, `id`, plus one level into a
wrapper), and failing that as the first UUID-shaped run in the file name,
which is how Claude Code names its files. An empty glob means the profile
cannot be asked, and nothing goes looking.

**The first line, never the file.** A Gemini transcript on the machine this
was written on had reached 1.6 GB. `json.load` on that is not a slow sidebar,
it is a dead one - so `session_id_of` opens the file, reads one line with a
64 KB cap (a file with no newline in it at all must not arrive in memory
whole) and closes it. A test writes invalid JSON as the second line, so
anything that read the file whole would fail it.

The launch time is what keeps yesterday out. The glob has no idea which
project it is looking at - gemini's directories are named for the project on
this machine though its documentation says a hash, and codex's are not - so
"the newest one" is only the right answer because this tab is what has just
been writing. `mark_launch` records the moment on the agent's pane as
`@sticky_launched`, taken before the pane is created and only for a profile
that has something to learn; a file older than that is somebody else's
conversation and is never adopted.

**Where it runs.** In the sidebar, because it is the only thing still alive
after the tab opens and it already knows the pane. Three gates, all read once
at startup: the profile has a glob and does not name its own sessions
(`can_discover`, which keeps every Claude tab out of this path entirely),
`@sticky_agent_session` is not already set, and the tab is younger than
`DISCOVER_WINDOW` (60 s). Then at most one glob and one first-line read every
`DISCOVER_EVERY` (5 s), after the frame is on screen rather than before it,
until the id is found or the tab is past that same minute. While it is
hunting, the interval also caps the `select` timeout - nothing in tmux can
say "the agent has written its transcript now", so this is the one thing in
the loop genuinely on a clock, and it is on one for at most a minute.
Afterwards `hunting` is False, the timeout goes back to `SIDEBAR_IDLE`, and
the whole mechanism costs one comparison a pass. Measured with a stand-in
agent that never writes anything: 0.12 s of CPU over the first minute, and
not a measurable tick more in the thirty seconds after it gave up. An agent
that never writes a transcript is a normal outcome, not an error, and
nothing is printed about it.

**What the id is for, and what it is not.** It is recorded as
`agent_session`, a field of its own in the window record, and it reopens the
conversation. It is *not* the store key: the notes were written to the
`tab-<hex>` directory, keyed as they are, and moving the store would strand
every note already on screen. The two ids stay apart in `resume_command` for
the same reason - `session` is the key the notes are filed under, and only
`agent_session` is a name any agent has ever heard of.

Codex and antigravity keep no transcripts as files, which is the whole reason
`state_db_glob` exists beside `transcript_glob`. Every guide describes codex
JSONL rollouts under `~/.codex/sessions/`; 0.153.4 installed on 2026-09-08 has
no such directory, and keeps sqlite instead - `~/.codex/state_<n>.sqlite`,
whose `threads` table has `id`, `created_at`, `created_at_ms` and `cwd`, with
`rollout_migration_state` beside it as the receipt for the change. Antigravity
keeps the same *shape* under different words:
`~/.gemini/antigravity-cli/conversation_summaries.db`, table
`conversation_summaries`, with `conversation_id`, `last_modified_time` and
`workspace_uris` among its twenty columns, read off the live schema on this
machine rather than off any documentation. Either row is a better answer than
any file was: it carries the project, so the conversation is matched to *here*
instead of to whichever file was touched last.

So the words are on the profile - `state_db_table`, `state_db_id_column`,
`state_db_time_columns`, `state_db_project_column`, beside the glob - and
`conversation_in_db` writes the one sentence they go into:

```
select <id>, <times...> from <table>
where <project> like '%' || ? || '%'
order by <times... desc> limit 1
```

which for codex is `select id, created_at, created_at_ms from threads where
cwd like … order by created_at desc, created_at_ms desc limit 1`, exactly
what it asked before, and for antigravity:

```
select conversation_id, last_modified_time from conversation_summaries
where workspace_uris like '%' || ? || '%'
order by last_modified_time desc limit 1
```

A profile naming a glob but not all four of the rest is never asked at all.

**Two formats are unknown, and are allowed for rather than guessed.** The
antigravity table has zero rows on the machine this was written on - nobody
has held a conversation in it yet - so neither has ever been seen written.
`workspace_uris` is plural and may hold a bare path, a `file://` URI or a
JSON list of either, so the project is matched with `like '%' || ? || '%'`
against its realpath, which reads all three alike; a realpath is long and
specific enough that a substring is not loose in practice, and a row
belonging to another project still cannot match one - which is its own test.
`last_modified_time` is declared `datetime`, which sqlite does not enforce,
so it can arrive as an integer, a float or an ISO-8601 string; `unix_time`
reads all of those - and codex's seconds and milliseconds, whose column names
do not settle the scale - and answers 0.0 for anything it cannot read, which
the caller takes as a row with no time on it rather than as a row too old to
want. That last part is a deliberate trade: a row for this exact project,
looked at within a minute of the tab starting, is that tab's conversation,
and refusing it would lose the feature outright over a column nobody has yet
seen written.

The database belongs to another program, so `conversation_in_db` opens it
read-only with a short timeout and treats a missing table, a locked database
and a moved column alike - the profile learns nothing, and the tab comes back
on `resume --last` or `--continue` as it did before. Codex's flags were read
back off `codex resume --help` on the same version and match what the profile
carries.

## Which agent is in which tab

One character hard against the tab's name in the status line, from
`Agent.mark` - no space, because a mark floating between two tabs belongs
to neither of them to look at.
Which agent rather than merely whether: with several profiles the useful
question is usually which one is in tab 3.

It is a *window* option, `@sticky_mark`, set where a tab is made. A pane
option would have been the obvious place - `@sticky_agent` already is one -
and would have come and gone as focus moved, because the status line
resolves a format against whichever pane is active and half of a sticky
window is the sidebar.

A tab that printed and then went quiet for `DONE_QUIET` is waiting to be
read, and its mark is highlighted until somebody arrives. The sidebar is
what notices - it already hears every time the agent prints - and silence
is the signal, so the select timeout is capped at the deadline or nothing
would wake it to look. The tab being watched is never marked: there is
nothing to tell somebody already reading it. A bell would have been the
obvious signal and is not one, because ringing it is a thing each agent
chooses.

The clearing hooks are set by `install_hooks` rather than written into the
config, for the same reason `pane-exited` is: a server that was already
running when sticky arrived never sourced one. Both actions go in a single
hook value rather than being appended, because `install_hooks` runs on
every start and appending would grow the list a copy at a time.

`window-status-format` keeps tmux's own `#F` on the end, so the current-tab
`*` and the zoom `Z` still show, and a window sticky did not open has no
`@sticky_mark` and looks exactly as it always did.

## Sending a batch later

`commit --at 4h` writes a deadline instead of pasting. An agent that has
run out of turns until midnight is the case it exists for: write the notes
while you are looking at the output, and let them go when it can answer.

The deadline is a pane option, `@sticky_send_at`, holding a unix time and
optionally the tab to send to - `1789504372:3`. A pane option rather than a
sleeping process, because a process would not survive the sidebar being
restarted and would outlive the tab if it did; and the sidebar is what
watches it, being the only part of sticky awake between one keypress and
the next. The select timeout is capped at the deadline, the same way it is
for the settle and the quiet.

`when_to_send` reads a wait (`90m`), a time of day (`00:32` or `8pm`), and
a date and time (`2026-09-16 00:32`) for when an agent has said which day
its limit resets. A meridiem is allowed on the clock because agents write
times the way people do; it is rewritten to 24-hour before anything parses,
so there is one parser rather than two that disagree. A bare time already
past today means tomorrow, which is what somebody typing `00:32` at
midnight means and never the opposite. Anything it cannot read is refused
rather than guessed at.

An agent that has run out arms its own clock. The moment a tab goes quiet
is the moment to tell why it stopped - finished, or out of turns - because
the notice is the last thing it printed, so the same `reset_time` runs
there and, if it finds a time, sets the deadline to that plus
`CONTINUE_GRACE`: a reset time is when an agent starts working again and
not a moment before. What goes at the deadline is one word, typed rather
than pasted, since an agent that folds a long paste into a placeholder
would fold this too.

A sidebar that has just started has no way of knowing whether the tab in
front of it has been quiet for a second or since last night, so it begins
as though the agent had just printed: the first quiet is examined like any
other, and a notice already on screen is found there. That is what makes
`reload` pick up an agent that ran out while nothing was running to notice
it. Reattaching needs nothing of its own - a client leaving does not stop
the sidebar, and arming has never needed anyone to be watching.

`CONTINUE_TRIES` is three attempts at a wall rather than three attempts
ever: a turn that ends without a limit notice, and that the clock did not
ask for itself, hands the three back. The distinction is worth the flag it
costs, because the alternative is a tab that ran out once spending the
rest of its life one strike from the end.

Neither half of that can be read off the screen alone. An agent that gets
past its limit leaves the old notice sitting above the answer, well inside
the `RESET_ROWS` the scan looks at, so the notice last acted on is
remembered and the same one is never acted on twice - otherwise a tab that
recovered at midnight would set a clock for the following midnight. The
count is counted in a pane option so that a sidebar restarted by `reload`
does not hand out three more. It is the only part of
sticky that acts on an agent's behalf without being asked, which is why it
is bounded, why the tab shows `⧗` the whole time it is waiting, and why the
footer says the hour: it should never be possible to wonder whether
something is about to happen.

The deadline is the same option a hand-set timer uses, with a third field
for what to say - `<when>:<tab>:<what>` - so both kinds share one clock, one
footer and one way of being called off.

A clock is read at two different moments and wants two different answers.
Now, the question is how long: that gets a row of its own, naming what is
going - `⧗ sending "continue" in 40 min` - because a tab that sends
something while nobody is looking is the one thing in here that should
never arrive as a surprise, and because the footer is a row of
abbreviations, which is the wrong register for it. At four in the morning
the question is the hour instead, and that stays in the footer, written
`⧗ at 00:10`: without the `at` it is four digits and a colon beside an
hourglass, which is the shape of a stopwatch and gets read as how long the
tab has been idle - a question the sidebar does not answer.

The scan is deliberately short-sighted, and both halves of that were
bought with a false positive. `RESET_ROWS` is ten rows up from the last row
with anything on it, because a notice is the last thing an agent says
before it stops: all the window has to clear is the agent's own furniture
below it, measured at six rows for codex and six for Claude Code's input
box. Anything further up is something the pane is talking about rather than
something it is doing - and a tab in this very repository armed itself off
a line of `docs/DEV.md` describing this paragraph.

`LIMIT_SAID` wants the phrase and not the word for the same reason. The
line that armed a tab here was
`gh run list --limit 40 --jq '.createdAt[5:16]'`: a limit, and two numbers
with a colon between them, read as an agent asking to be resumed at twenty
past five. A shell is full of lines like it, so what is asked for is the
kind of limit said in front of the word - `usage`, `rate`, `weekly`,
`daily`, `5-hour` - or the word and then what it did, `resets` or
`reached`, with whatever punctuation the vendor put between them.

Every part of that was paid for by a notice that went unread:

    You've hit your weekly limit · resets Sep 19 at 4am (Europe/Berlin)

`weekly limit` was not a phrase it knew, the separator was a `·` rather
than a space, the date came with no year, and there was an `at` between the
date and the hour. A missing year is taken as the coming one, which is this
year unless that has gone by more than three hundred days - across a new
year `Jan 1` means next year, while a `Jan 2` read in September is a stale
notice and not a clock to keep a tab on until the following winter. The
timezone in the brackets is ignored: it is the agent printing the reader's
own, so local is what it means. None of
this can tell a notice from an agent quoting one, which is a thing that
only happens while working on sticky itself; the row it read is kept in
`@sticky_continue_saw` so that the next inexplicable clock can be asked
what it saw instead of guessed at.

The row is also the button. A click on it moves the deadline to
`@sticky_send_at_off`, which nothing reads but the row that draws itself
struck out, and a second click moves it back - parked rather than thrown
away, because a clock you have turned off is one you may well want back and
the hour it was set for is not a thing anybody should have to remember. It
reaches `cmd_click` through the same hit list the notes use, under an id no
note can have. Off has to mean off, so the arming scan is skipped entirely
while a tab is stood down: it reads a pane when it goes quiet, and would
otherwise find the same notice a minute later and start the whole thing
again behind your back.

Two notes can land on the same row, because the same line marked twice is
one quote with two things to say about it. `resolve` is right to give both
of them that row - they both match the text exactly - so the drawing is
where it has to be handled: rows are grouped before anything is written,
the quote is said once, and each note's own first row carries its own
button. Drawn one at a time instead, the second is written over the first
and `limit` collapses to a single line, which leaves a note that exists
only in the pending count: not on screen, not in either band, nothing to
click, and still sent when the batch goes.

`t` in the sidebar asks, rather than making you leave the tab for a shell.
The prompt opens filled in with whatever the pane says about its own limit:
`reset_time` takes the last rows that have anything on them and wants the
word "limit" and a clock after it on one row - a colon or a meridiem, since
`resets 8` could be an hour or the eighth of something. It reads the pane
joined and with a little history, because the longest of those notices is
wider than a pane with a sidebar beside it and opening the sidebar reflows
what was printed before it.

Getting that wrong costs nothing, which is the whole reason it is allowed
to guess: the answer is a default in a prompt you can edit. A vendor that
rewords its message leaves the scan empty-handed, the prompt opens blank,
and you type the time. Nothing is ever sent on a guessed time without
somebody having seen it and pressed Enter.

## Sending a batch somewhere else

`C-g 1`-`9` from the sidebar, nine bindings generated by `send_to_tab_keys`
because tmux binds a key and not a range. Each carries `select-window` as
its other branch, so the digit does what tmux has always done with it
everywhere except the one pane where a batch of notes is what you are
holding - taking the key outright would have cost something used all day to
buy something used now and then.

It was a bare digit in the sidebar, and that is worth recording as a shape
to avoid. The sidebar forwards any character it has no use for to the agent,
so you can start typing with your eye on the notes; a digit was intercepted
instead, and intercepted it pasted the whole pending batch into another
conversation with nothing asked and nothing said. It happened: four notes
from one project turned up in another project's chat, and the only trace was
`committed_at` on four notes in the first project's store. A key that is
silent, irreversible and one press away from a key that types is the wrong
shape whatever it does.

Two mechanical notes. The digits are out of `SIDEBAR_KEYS`, which is what
`typing_through` reads, so they forward like letters. And
`send_to_tab_keys` takes the binary rather than leaving `@BIN@` in its
output: the text is spliced into the template *after* the template's own
`@BIN@` pass, so a marker left there reaches the file unreplaced - as it
did, and nine bindings pointed at a program called `@BIN@`.

Where a note is read from and where it is handed to are two questions, and
until now one answer served both. `commit --to-tab N` separates them: the
notes come from this tab's store, the paste goes to the agent in tab N.

The number is the one tmux prints in the status line, because that is the
number on screen when somebody decides where a note should go. `tab_pane`
asks the windows directly rather than counting them - a closed tab leaves a
gap in the numbering, and the status line shows that gap too - and skips
any pane whose `@sticky_role` is `sidebar` or `note`, since a batch pasted
into either would be typed at the notes instead of at the agent.

In the sidebar, `1`-`9` are bound to exactly that. A tab that is not there
says so and changes nothing: the notes stay pending, which is the right
failure - a batch marked sent that never arrived is worse than one still
waiting.

`C-g c` opens one, because the prompt asks which agent as well as which
project. A tab is two decisions and only the first was ever put: the agent
was inherited from the tab the key was pressed in, which is right nearly
always and never when what is wanted is a prompt of your own. So the second
line opens on the inherited answer and Enter takes it - the common case is
the keystrokes it always was - and typing over it is how you get a shell,
or codex beside a Claude tab.

Only what `installed_agents` finds is offered: a tab in an agent this
machine does not have is a tab that exits as it opens. The inherited one is
listed whether or not it is there, since it is demonstrably running next
door. Taking the offered answer is not the same as passing `--agent`, which
would stop the new tab inheriting the flags of the one beside it, so the
choice is only carried through when it is a change.

This is what retired `C-g T`. A separate key for the shell was a second way
to open a tab, and there is no room for two.

Agent tabs and everything else are drawn on two rows of the status line.
They are two kinds of thing, and one list holding both is a list you read
twice - once for the tab you meant and once past the tabs you did not. What
tells them apart is the mark: sticky gives every agent tab one, `$` is the
shell's, and a window sticky never opened has none, so `AGENT_TAB` is
"marked, and not the shell". The second row is labelled `other` rather than
`shell` for that last case: a window somebody made by hand belongs there
and is not one. Its badge is padded to the width of `sticky`'s rather than
written out, because two lists read as one list when their left edges
agree and as two ragged ones when they do not - which is most of what
having two rows was meant to fix.

Both rows are built here rather than left to tmux, because the filtering
has to happen inside the `#{W:}` loop. Leaving the separator where tmux puts
it - after each entry, outside the test - has every skipped tab still lay
down the space between two tabs, and the row reads `1:beta  3:gamma` with a
hole where the shell used to be, which is worse than either list alone. The
ranges and the alert styles are copied from the stock `status-format[0]`
rather than invented: a window list that behaved almost like tmux's would be
worse than one that behaved like nothing.

The second row is there only while something is on it, since a row saying
`other` and holding nothing is a line of the terminal spent saying there are
no others. `ROWS_HOOK` is a format and no more - no process is started to
decide how tall the status line is, which matters because one of the hooks
it hangs off fires on every change of tab. It is spelt `set -g status on`
for one row: `status` is a choice option, `1` is refused as an unknown
value, and a hook has no way of telling you so - it simply leaves the count
wherever it was. `count_rows` asks once more when a tab is finished, because
a tab is a window first and an agent tab a beat later when its mark is set,
and anything asked in between counts every tab as one of the others.

A second row also means the window is a row shorter, and `client_areas` had
`client_height - 1` written into it with "less the status line" beside it.
It asks `#{status}` now and reads the answer through `status_height`: `off`
is none, a number is that many, `on` is one. Getting it wrong is invisible
until a tall window, where it shows as the bottom line of the agent's output
sitting under the status bar for ever.

The `shell` profile is what makes this worth having. It is a tab with no
agent: `$SHELL`, read as the tab opens rather than written down, and no
session flags, no fork, no discovery, because there is no conversation to
name. Reading a log, a test run or a diff is the case - output worth
annotating is not always printed by something you can talk to.

## The fence around an agent

`sandbox.py`. Three fences are implemented - `docker`, `podman` and `bwrap` -
and the shape is a table so a fourth is a row rather than a branch in six
files. The row carries the program it drives (`cli`), what has to be installed
before it can be offered (`needs` - a separate question, because a fence can
fence without an engine), what to say when the engine is installed but not
answering (`down`, since docker has a daemon to start and podman a virtual
machine), whether it has to be told to keep your uid (`keep_id`), how many of
its own words sit between the marker and the agent's command (`follows` - an
image for a container, nothing for a namespace), whether it runs an image at
all (`uses_image`), and whether anybody has ever run it (`tested`, `caveat`,
spelled as `agents.py` spells them).

**The pane runs the container.** tmux starts `docker run -it ...` as the tab's
command and the docker client hands the container's stdio to that pty, so
sticky - which reads the pane, not the process - cannot tell the difference.
Nothing above `sandbox.py` knows a container exists, and nothing in
`sandbox.py` above `container_command` knows which engine ran it.

**The command line is the record.** `container_command` puts the container in
front of the agent's own command and ends the engine's arguments with
`-e STICKY_SANDBOX=<fence> <image>`, which is both a fact the agent can read
and the marker `split_command` counts from: the marker, the image, and
everything after that is the agent's. How many words follow the marker is
`Fence.follows`, declared by the fence and read back out of the marker's own
value, because the boundary is not the same for every fence:
`bwrap_command` ends bubblewrap's arguments with `--` and says the marker as
`/usr/bin/env STICKY_SANDBOX=bwrap`, one word where `--setenv NAME VALUE`
would have been two and found by nothing. Every function that edits a command
line - `with_words`, `without_session`, `session_named`, `resume_command` -
splits first, so a conversation id can never land on `docker run`. That one
rule is what keeps `--session-id`, `--resume` and `--continue` working
unchanged, including for an agent whose flags go first. Because the marker is
found rather than counted to, `--userns` being one more word in front of the
image costs nothing.

**The project is mounted at its own path** rather than at `/workspace`, so
the directory an agent files its transcript under - named after the project's
path - is the same name inside and out.

**The home comes back out.** The container's home is
`~/.sticky/sandbox/<agent>`, a bind mount, so the login survives the
container and the transcript is a file on this disk. `home_of` reads that
path back off the command line; a tab carries it on `@sticky_home`, and the
sidebar asks the pane each time it goes looking rather than holding it,
because `C-g B` can move a tab while it is running. One home per agent and
not per agent and engine: both engines are made to run as the same uid, so
the two can share it, and a tab moved between them finds its conversation
already where it will look.

**Rootless podman is not docker.** The one real difference, and the only place
the engines fork. docker's daemon is root, so `--user <uid>:<gid>` is obeyed.
podman has already put you in a user namespace by the time `run` is typed:
there your uid is the container's root and everything above it is a subuid, so
the same `--user` runs as a subuid - bind-mounted files come back owned by
100500 - and dropping it hands the agent root, which Claude Code refuses to
skip permission prompts as. `container_command` adds
`--userns=keep-id:uid=<uid>,gid=<gid>` for a fence whose row asks for it,
which maps you to you. The explicit form rather than a bare `keep-id` because
on macOS the user podman maps is the Linux account inside the machine VM,
whose gid is not the one the image's `agent` was built with; skipped when
`getuid()` is 0, where podman calls it an error. Verified on macOS, where the
engine is in a VM and virtiofs hands files back owned by you whatever the
container thought; on Linux the same flag needs the subuid ranges `useradd`
writes into `/etc/subuid`, without which podman runs and `keep-id` does not.
`one_uid` asks podman for the map it would use (`podman unshare cat
/proc/self/uid_map`) and, when it is a single line of a single id, the line
carries neither `--user` nor `--userns` but `-e IS_SANDBOX=1`: container root
is you, so root is who the agent runs as. Seen on Ubuntu 24.04 as far as `id`
and a touched file; a whole tab there has not been watched yet. The
Dockerfile's `chown` is allowed to fail for the same machine.
Everything else was checked and is the same on both: `-e NAME` with no value, absent variables dropped
silently, `--init`, `--label`, `--filter label=`, a local short tag resolving
locally, and a client that forwards a signal to its container.

**Two image stores, one tag.** docker and podman do not share images, so
`sticky-agent:latest` is two images and "is it built" has an answer per
engine. Every image function takes the cli being asked - `image_built`,
`build_image`, `runs_in_image` - `sandbox --build [HOW]` fills
one store (`engine_named` resolves "which", defaulting to the fence a new tab
would open in), and `sandbox` prints the state on each fence's own line. One
tag and not two because the stores already separate them and a tag names what
an image is. `daemon_running` is a cache per cli for the same reason: one
boolean for the machine would have had podman inherit docker's answer, which
offers a fence that cannot start and kills the pane as it opens. Its probe is
a bare `info`, because `info --format {{.ServerVersion}}` is a docker field
and a template podman cannot execute makes it exit non-zero - a running engine
reported down.

**Boxing in place.** `cmd_refence` respawns the pane rather than opening a
tab, which keeps the pane id and with it the sidebar pairing, the store and
the notes. Two things it has to get right. The agent restarts, so the
conversation is copied into the home it is about to look in first
(`carry_history`, newer wins) and the tab refuses to move rather than arrive
without it. And a container client killed outright leaves its container
running, so `drain` sets `remain-on-exit`, asks the client to stop - which
both clients forward, and `--rm` clears up - and waits for the pane to be dead
before respawning over it. `drain` signals the pane's process and so has
nothing engine-shaped in it.

`C-g B` is bound to `--sandbox default` - the fence chosen for new tabs, or
with none chosen the first this machine can run - and `C-g b` to `off`; any
other fence is reached from `refence --sandbox NAME`.

The move itself builds no image: a keystroke that goes quiet for three
minutes is a keystroke that looks broken. A missing image is said in the
prompt the key opens (`refence --confirm`), which asks "build it now?" and
on `y` builds there through `build_when_ready`. The three checks that could
leave a tab dead - no daemon, no image, no such program in it - all happen
before anything is killed.

**Grants.** `~/.sticky/sandbox/grants.json`, one list of `{path, write}` per
project path. `grant`/`revoke`/`granted` keep it, `grant_args` says it in a
fence's own words (`-v p:p[:ro]`, or `--ro-bind p p` / `--bind p p`), and
`refence` puts it on every line it composes, ahead of `--sandbox-arg`. So
`--allow-read`/`--allow-write` only write the list down before the line is
built, and `cmd_grant` is `cmd_refence` to the fence the tab is already
behind (`--again`), which is what respawns the pane and resumes the
conversation. Checked live against docker: absent, granted, readable and not
writable, revoked, absent.

**Requests.** `tool_args` writes `sticky-request` and the note that tells
the agent about it (`brief()`) into `~/.sticky/sandbox/tools` and mounts
them read-only: the script on a container's PATH and under `/sticky` in a
namespace, the note where the agent reads standing instructions. Nothing of
either is written into the fenced home.
The script takes any number of paths (`--write`/`--read` switch the mode for
those after, `--why` the rest) and drops `cwd / why / mode<TAB>path...` in
`<home>/.sticky-requests/`; `requests_for(home, project)` reads the ones made
under a project and `asked_for` merges them. The sidebar asks every
`ASK_EVERY` seconds and `ask_line` takes the row a clock would have.
`grant --ask` (the key) opens `grant --review` in the floating prompt pane:
`grant_plan` resolves each path's realpath and `linked_places` (a bounded
walk, collapsed to mountable places), `ask_review` prints it with the
restart warning and reads y/a/r/n, `apply_plan` writes the grants, and the
restart is handed to tmux as `refence --again` so a prompt pane that closes
cannot cut it off. Live against docker: asked from inside, approved with
`--approve y`, mounted. The review pane itself has not been opened by a key.

**The review, in full.** `grant_plan` merges what was asked into one row
per real directory (strongest mode, covered rows dropped) and
`linked_places` walks the whole tree with a progress callback, stopped only
by Ctrl-C. `ask_review` fits the screen to the pane (the link page shrinks
to three, then spacing and wording), reads with `prompt_line` so Esc is a
key, takes only exact answers, and toggles `checked` from `numbers_in`. The
sidebar opens it (`grant --ask` via `run-shell -b`) once per request file.
`outcome_text` is typed into the agent's box by `sidebar.prefill` - straight
away on a refusal, and by `refence --say` after the respawn, once two rules
are on screen. The whole chain runs in the docker integration test: asked
from inside, opened by itself, a sentence refused, `y`, restarted, told.

**Not trusting a fenced home.** The agent's home is a host directory the
agent arranges, and the host reads and writes in it: `stays_in` and
`write_inside` are asked first by `requests_for`, `sign_home` and
`carry_history`; request text goes through `plain`; a grant stores its
realpath and mounts that (`granted_rows`), so a swapped name is not followed
at the next restart.

**Whether a fence works.** `try_out` runs a tab's own line with `-it` made
`-i` around a scratch project and wants a file back owned by you;
`sticky-chat sandbox` runs it for every fence that is installed, answering
and built. `what_to_do` reads the three sysctls that refuse bwrap a user
namespace, and `store_notes` says when a rootless engine's image store is on
a network filesystem or nearly full.

**The GPU and the base.** `gpu_args` is put on every line by `refence`,
ahead of the grants: `--device` for each `/dev/nvidia*` character device, the
driver's sonames (`gpu_libraries`: real file onto `libcuda.so.1` and the
rest) and `nvidia-smi`, read-only; `--dev-bind` of the devices alone for
bwrap. Found by hand on Ubuntu 24.04 with rootless podman - nvidia0 +
nvidiactl + libnvidia-ml for `nvidia-smi`, nvidia-uvm + libcuda for a PyTorch
matmul - and not yet run through sticky there. `host_base` passes
`--build-arg BASE=` so the image is the host's own Ubuntu or Debian release;
the Dockerfile copies node out of node's image onto it. Both bases were built
with docker on a Mac, uid 1000, and ran `claude --version` and `python3`.

**The git relay's login.** `netgate.py` carries git for a fenced tab, and
its docstring is the description. The login is the part with a choice in it.
The relay asks `git credential fill` and forwards the request over HTTPS
with what it gets. If the forge answers 401 - there is no credential, or it
is stale - the same request is served by `ssh git@<host> git-upload-pack
'<repo>.git'` run on the host (`ssh_command`, `_relay_ssh`): one process for
each HTTP request, its first words passed over on a POST, its stdin closed
after the body. Which way worked is remembered for each repository and
service, so a POST does not send its body to an HTTPS that will refuse it;
with nothing remembered, a POST is preceded by an `info/refs` GET that finds
out. A push is read and held before the way is chosen, so the rules are the
same on both. Neither the credential nor the key enters the sandbox. The
tests put `git upload-pack <bare repo>` in the place of ssh, which speaks
the same on stdin and stdout; no real SSH server has been tried.

**The namespace fence.** `bwrap`, and untested: written from bubblewrap's
documentation on a machine that cannot run it, so the tests cover the
composed line and one integration test skips itself everywhere but Linux.
`bwrap_command` is where the reasoning is, at length, including what it does
*not* fence - the network, /usr, the uid - and why there is no
`--new-session` (setsid would take the pane's controlling terminal with it,
and Ctrl-C would stop reaching the agent). Three places it is not simply a
row in the table. `Fence.uses_image` is false, so `build_when_ready`,
`image_built` and `runs_in_image` are skipped and the question "is the agent
in there" is answered by `unreachable`, which is a path question: the program
is the host's own, and an agent installed under the home this fence replaces
is not in it. `home_of` reads the home off `--setenv HOME` and the `--bind`
onto it rather than off a fixed `/home/agent`, because the home goes on top
of *yours* - the passwd file in there is the host's and says where your home
is, so covering that path is what keeps `~` and `$HOME` the same answer. And
`drain` has nothing to do: `--die-with-parent` means the pid namespace goes
when bwrap does, including under the SIGKILL `respawn-pane -k` sends
anyway.

Being untested has one behavioural consequence, in `suggested_fence`: a fence
with `tested=False` is listed by the prompt and chosen by hand, and is never
what the prompt offers, because a suggestion that breaks the first tab after
an upgrade is worse than none. Taking a tab through it end to end on a Linux
box and setting `tested=True` is the whole of what is left to do.

## A suggestion is not a default

**Superseded:** `default_fence()` is now `remembered() or suggested_fence()`
again, on request. What made the inference a bug is handled in `fence_tab`
(asks before a build, builds nothing without a terminal, steps aside to the
host when the fence cannot be had). The history below is kept for why those
guards exist.

`suggested_fence` and `default_fence` are the same question asked of two
different people, and conflating them shipped a bug worth keeping the shape
of. `default_fence` used to infer its answer - the strongest fence this
machine can run, which on any machine with a container engine up is `docker`
- and that inference reached `fence_tab`, which fences a tab that named no
fence of its own. The result: `sticky-chat start` on a machine where docker
happened to be installed pulled a base image and built for minutes before
the first pane came up, for a fence nobody had asked for. On a shared Linux
box it then failed, because apt cannot drop privileges inside a rootless
container with a single uid in its map.

So they are apart now, and the split is the fix:

- `suggested_fence()` infers, and only the prompt reads it - as the value
  pre-typed on the `sandbox>` line, where it is a thing you can see, edit and
  accept. An empty line there is that same value, the way the `agent>` line
  reads one, rather than an inference taken a second time.
- `default_fence()` is `remembered() or "off"`. No inference at all. A tab
  that was not asked gets what you answered last time, and before you have
  ever answered it gets the host.

The second half is `fence_tab`, which asks before a first build: a container
fence that came off the choice file, on an engine with no image in its store,
gets one question with Enter meaning yes, and `n` opens the tab unfenced with
the one line that builds the image later. An explicit `--sandbox docker`
skips the question - naming a container is asking for the image it runs in,
and a script that passes the flag should not stop on a prompt - and so does a
tab whose image is already built, because then there are no minutes to spend.
`ask` returns `""` with no tty, which is not `"y"`, so nothing builds behind
a `run-shell` either.

What this costs: a machine that has chosen `docker` and then lost the image
opens unfenced rather than refusing to open. That is deliberate and it is the
same stance `unavailable` already took - a preference should not be able to
make `sticky-chat start` fail - but it is the one place where saying nothing
and reading nothing leaves you with less fence than you asked for, which is
why the line it prints says so rather than being quiet about it.

## apt inside a rootless container

The Dockerfile's first `RUN` is a concession to how podman maps uids:

```dockerfile
RUN echo 'APT::Sandbox::User "root";' > /etc/apt/apt.conf.d/00no-sandbox
```

apt drops to the unprivileged `_apt` user to fetch, and a rootless container
whose uid map holds a single id cannot do it: `setgroups 65534 failed -
setgroups (1: Operation not permitted)`, then `Method http has died
unexpectedly`, and the build ends at step 2 having pulled the base image for
nothing. The usual way to meet it is a podman on a machine whose
`/etc/subuid` has no ranges for your account - a managed Linux box with an
NFS home is the shape of it, and podman says the other half out loud:
`Network file system detected as backing store`. Fetching as root is apt's
own documented answer, and inside an image built once from a file you can
read there is nothing for the privilege separation to protect.

It is in the template, so a machine that has never built gets it. A
`~/.sticky/sandbox/Dockerfile` written by an earlier version keeps the file
it has - `write_dockerfile` never overwrites, which is the point of it being
a file - so that machine needs the line added or the file deleted. A failed
build leaves the base image and the layers it got through in that engine's
store, and the next build reuses both, which is why `build_image` names the
file and the retry rather than talking about cleaning up.

## Why a scroll used to freeze the session

Two things, both found by measuring rather than by reading.

**A global fit on every mode change.** `pane-mode-changed` ran
`sticky-chat fit` with no target, which wakes *every* sidebar - ten Python
processes capturing their pane, re-placing their notes and redrawing at
once. It fired entering copy mode and again leaving it, and `copy-mode -e`
leaves whenever you reach the bottom, so a wheel wiggle fired it repeatedly.
The `kill -USR1` beside it already wakes the one sidebar with something to
redraw, so the fit now takes `--wake "#{window_id}"` and costs one.

**An unbounded search for the marks.** tmux's copy-mode search scans the
whole history and marks every match in it, and the cost is linear in both
the rows and the number of alternatives. Measured on a 178-column pane:

| history | alternatives | search |
|---|---|---|
| 60,000 | 1 | 0.26 s |
| 60,000 | 8 | 0.85 s, and 4 s with the machine busy |
| 2,000 | 8 | 0.04 s |

The tabs on the machine this was found on held 21k, 23k, 29k and 194k rows,
and the pattern was eight quotes chosen off the front of the store - so for
notes taken an hour ago it matched *nothing*, which is the most expensive
search there is: a full scan with no early exit, every time you turned the
wheel.

So `mark_pattern` is bounded twice. `within` is the last `MARK_HISTORY` rows
plus the live screen, captured once (10-20 ms), and a quote that is not in
there is never searched for - which turns the ordinary case into no search
at all. And the count is what the history affords, `MARK_BUDGET` over the
row count, so a short history still lights eight and a long one lights one.
Past the budget the lighting is skipped: a pane that has printed two hundred
thousand rows would cost most of a second of frozen server to light, and the
sidebar lists those notes anyway. Measured after, on 60,000 rows: 0.12 s
when nothing can match, 0.34 s when something does - and most of that is
Python starting.

## Stopping what a tab is running

`C-g k` → `cmd_kill`. The pane's own process is never signalled: everything
descended from it is, deepest first, and killing the pane's process is
killing the tab, which tmux already has a key for.

Parentage rather than process group, which is the whole point. A terminal
sends Ctrl-C to the foreground process group, and the runaway that prompted
this - a `node` under a `bash` under a shell, driving a Tauri app - sat in a
group of its own, so the keystroke reached a script that trapped it and
never the thing running. `running_under` walks the parent links instead, and
then unions anything holding the pane's tty, which catches a job whose
parent exited and left it re-parented to pid 1. A child that detached from
the terminal too keeps nothing that ties it to a tab, and `--list` is honest
about showing only what can be traced.

`ours` is why it does not kill itself. From a key binding this runs as a
child of the tmux server and is nowhere near the pane; run from inside the
pane - your own shell, or the agent's Bash tool - it is a descendant of the
very tree it is about to signal, so this process and its ancestors come out
of the list first.

SIGINT, SIGTERM, SIGKILL, two seconds each. INT first because it is the
Ctrl-C that actually arrives when addressed by pid rather than by terminal;
the escalation is short because something that ignored INT will not answer
it five seconds later.

## Carrying a tab on

The limit clock in `cmd_sidebar` arms itself off a notice. `C-g a` is the
same word sent for the opposite reason - the agent stopped because it
believed it had finished - and it is asked for rather than inferred, because
an agent that says it is done is usually right.

The count is a pane option, `@sticky_autocontinue`, read with everything
else the pane is asked each pass and written back by `carry_on`. That is the
whole of the coupling: `cmd_auto` sets a number and the sidebar's next pass
sees it, so the key needs no channel to the loop, a `reload` keeps the arm,
and `tmux show-options -p` answers what a tab is about to do. `-1` is
without end, which is `C-g A`; pressing it again clears the option, because
one key that means "not this" beats a third binding.

It fires in the same `DONE_QUIET` branch as the clock, in the `elif not
when:` arm - that is, only where nothing is waiting on a limit and the agent
has actually stopped - and last of all in there, since the bookkeeping above
it is about the turn that ended and this starts the next one.

**The two rails.** The thing to be afraid of is an arm that cannot tell work
from nothing, typing `continue` at a pane that has exited to a shell every
few seconds until morning. One rail is the screen: a window that redrew to
exactly what it was did nothing with the word. The other is the clock, and
it is the one that catches a line-oriented agent, whose screen *has* changed
- by the width of the echoed word - and which gives itself away by stopping
a fifth of a second later; `AUTO_WORKED` is where that line is drawn. Either
answer takes the count off the pane, not merely out of the loop: a
stand-down that forgot the option would be read back as a live arm on the
next pass, which is exactly the bug that shipped first.

`auto_at` is on `time.monotonic()`, like `printed_at`, and not on
`time.time()` like the clock's `deadline`. Mixed, the difference between
them is a number in the billions, every turn reads as having achieved
nothing, and an arm of five spends one - which is how the first version
behaved.

## Remembering tabs

`~/.sticky/windows/<session-id>.json` holds one record per tab: the project,
the command line it was launched with, the note store, the sidebar width,
the virtual-row height, and when it was last seen. One file per tab means no
central list to lock and no ordering problem between tabs; a tab that never
returns simply leaves its file for `resume` to offer or forget.

The session id is the key, and sticky chooses it where it can: `cmd_start`
adds `--session-id <uuid>` unless the command line already names a session
(`--resume`, `--continue`, `-c`, `-r`, `--session-id`) - or the profile has
no such flag, which reads here exactly as a bare `--continue` does, and the
key becomes a `tab-` name of ours. Claude honours a supplied id for a fresh
session and alongside `--continue --fork-session`, so a fork gets an id of
its own by the same route rather than needing to be discovered afterwards; a
fork on an agent that names its own conversations gets a `tab-` key instead.
`resume_command` turns a stored line back into a resuming one: it drops
`--session-id`, `--continue` and `--fork-session` - the fork already happened
- and adds `--resume <id>`.

Which id, and what happens without one, is the whole of the rest of it.
`agent_session` - the id learned from the transcript - wins where there is
one; otherwise the key, unless it is a `tab-` name of ours, which no agent
has heard of. With no id at all the line gets `continue_flags` instead, so a
codex tab comes back on `codex resume --last` rather than on a bare `codex`,
which would be a new conversation wearing the old notes. A line that already
names a conversation is left exactly as it is, and an agent with neither kind
of flag is handed nothing. So, for the same tab, discovered and not:

| profile | id learned | id never learned |
|---|---|---|
| `claude` | `claude --resume <uuid>` (never discovered: it was ours) | `claude --continue`, as it was started |
| `gemini` | `gemini --resume <uuid>` | `gemini --resume` |
| `codex` | `codex resume <uuid> -m gpt` | `codex resume --last -m gpt` |

`cmd_resume` says "the conversation starts fresh" only when that is what will
happen - when the line it is about to run names no conversation at all, which
is now `generic` and nothing else.

The sidebar refreshes its own record once a minute, so `resume` can order
tabs by when they were last really in use rather than when they were made.

`open_tab` waits briefly after creating the window: a session id Claude will
not accept dies about then, and the empty result sends `reopen_tab` down the
fallback path, which reopens the same project on a new conversation. That
function is where a record becomes a window: `resume_command` for the line,
`open_tab` for the window, and the retry without the id when the
conversation has gone. Both ways in go through it - `resume` from a shell
and `C-g o` from inside the session - so the two cannot come to disagree
about what reopening a tab means.

**The order a set comes back in.** `known_windows` answers most-recently-seen
first, which is right for a list you choose from and wrong for putting a set
back: reopened in that order, a session came back with its tabs shuffled
into the order they had last been *touched*. `in_tab_order` sorts by the
`index` a record keeps - written when the tab is made and refreshed by the
sidebar's minute heartbeat, so moving a tab with tmux's own `swap-window` is
followed rather than undone - and `cmd_resume` reopens through it. A record
with no index, which is every record written before this existed, sorts
after the ones that have one, oldest first.

One trap worth knowing, met while testing this: `open_tab` records the index
of wherever the tab landed, so a resume that placed a set wrongly then wrote
that wrong order down as the truth. With the ordering fixed the re-record is
a no-op, but it means a test has to start from fresh records to measure
anything - the first run cements whatever it did.

## Picking one tab to reopen

`resume` is every record in turn, `[y/n/a/q]`, in a terminal. `C-g o` is the
other half of the same question: the tab you want *now*, from inside the
session, without a shell to run anything in. It opens the same floating pane
`C-g c` does, running `sticky-chat reopen`, which prints the remembered tabs
newest first and reads a line with `prompt_line`:

```
  1  sticky-tmux-for-claude  claude  just now  same conversation
  2  notes-app               codex     3d ago  its last conversation
  3  scratch                 gemini    5h ago  same conversation
  4  aider-thing             generic   20 Feb  a new conversation
```

Four columns because there are four things you choose by: which project,
which agent, how long since it was last open, and what reopening it actually
brings back. That last one is read off the line `resume_command` produces
rather than worked out again — an id on it means that very conversation,
`--continue` or `codex resume --last` means the last one in that project,
and a line saying nothing about conversations means the tab and its notes
around a fresh one. A row cannot promise what the command will not do.

Enter with nothing typed takes the first, since the tab you want back is
nearly always the one that went away last. A number picks that row. A number
that is not a row is refused with what you typed still on the line to
correct, exactly as a path that does not exist is at the new-tab prompt —
the alternative is a pane that closes having opened nothing, and no way to
tell which of the two happened. Esc closes it and takes nothing with it, and
so does clicking away, which is the sweep sending SIGHUP.

Only what fits in the pane is listed, and only what is listed can be picked:
choosing by a number you cannot see is not choosing, and `resume` still
offers the whole list.

**A tab that is already open is not offered.** Reopening one would put a
second tab on a conversation that is still running, which the agent either
refuses or - worse - takes. `last_seen` cannot answer that question, because
the sidebar of a running tab is exactly what keeps its record warm, so
`tabs_showing` asks the panes instead: the agent's pane carries
`@sticky_session` and the sidebar beside it `@sticky_store`, and a record
matching either is a tab you are already looking at. A record whose project
directory has gone is left out too, since `open_tab` would refuse it.

## Quitting

`cmd_quit` saves nothing new: records are written as tabs open and refreshed
by their sidebars while they run. What it adds is the shape of the moment -
`open_at_quit` is set on the records of tabs that were open and cleared on
the rest - so `resume --last` can offer that set back rather than everything
ever opened. Then it kills the server. An agent mid-answer loses that turn,
since only completed exchanges reach the transcript. The question it asks
first names the agents actually in the tabs, read off `@sticky_agent`, so
"stop Claude?" is not asked beside a codex tab.

`--last` implies taking them all: having just asked for the set you closed,
being asked about each one again would be a poor joke.

## Further reading

`PLAN.md` is the design. `NOTES.md` is the research behind it, including
what was checked in the tmux and iTerm2 sources and in the Claude Code
binary.
