# Sticky-Chat

[![agents](https://img.shields.io/badge/agents-claude%20%C2%B7%20codex%20%C2%B7%20gemini%20%C2%B7%20antigravity-blue.svg)](#another-agent)
[![PyPI](https://img.shields.io/pypi/v/sticky-chat.svg)](https://pypi.org/project/sticky-chat/)
[![Python](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)
[![tmux](https://img.shields.io/badge/tmux-3.7%2B-blue.svg)](https://github.com/tmux/tmux)
[![CI](https://github.com/hrhodin/sticky-chat/actions/workflows/ci.yml/badge.svg)](https://github.com/hrhodin/sticky-chat/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Keep your thoughts linked: Attach sticky notes to chat output, then hand the quoted
text plus your notes back to the agent in one paste.

<img src="https://raw.githubusercontent.com/hrhodin/sticky-chat/main/docs/demo-claude.gif" width="640"
     alt="Three notes taken on what Claude Code drew, handed back in one paste">

Select any part of the output with the cursor: a few characters, a line, or
a block of lines. Then type a short note. The note is logged in a sidebar pane,
aligned with the output row it belongs to.
You then decide when to send the batch of pending notes to the agent's prompt, continuing the discussion in a single thread, or to fork into a new tab window.

It is a few thousand lines of Python with no dependencies, driving the tmux
you already have. Sticky sends nothing to the outside and neither the agent nor tmux is patched or replaced: 
sticky-chat runs on its own local socket (`tmux -L sticky`) with a config it
generates into `~/.sticky/tmux.conf`, so your sessions and key bindings
keep working alongside it.

Start it with `sticky-chat` (or shorthands `sticky claude`)  and possible arguments you would otherwise give to the agent.

## Requirements

- **tmux 3.7 or newer** (`tmux -V`). 3.7 is where floating panes arrived,
  which is what the note prompt is, and it also brings redraws inside a synchronized
  update, so the sidebar never tears. Until `pane-activity` reaches a tmux
  release, the sidebar checks the pane twice a second rather than being woken
  when the agent prints — cheap, but not free.
  sticky checks the version every time it starts and says so if it is
  older. A managed machine whose packaged tmux is older (Ubuntu 24.04 ships
  3.4) does not need root for a newer one:
  ```sh
  curl -LO https://github.com/tmux/tmux/releases/download/3.7c/tmux-3.7c.tar.gz
  tar xf tmux-3.7c.tar.gz && cd tmux-3.7c
  ./configure --prefix=$HOME/.local && make -j4 && make install
  ```
  then put `~/.local/bin` first on your `PATH`, and stop a sticky server the
  old tmux is still running (`sticky-chat quit`) so the next start is on the
  new one.
- **Python 3.9 or newer**. The program itself uses only the standard
  library, so it pulls in nothing else.
- **An agent.** Claude Code on your `PATH` as `claude` is the default;
  Gemini CLI and Codex CLI have profiles of their own, and `--agent-cmd`
  runs anything else that prints a transcript.
- macOS or Linux; Windows only inside WSL. No admin rights are needed.
- **docker or podman**, only if you want a tab to run the agent inside a
  container — see [keeping the agent inside a
  fence](#keeping-the-agent-inside-a-fence). Either will do and they are
  offered side by side. Without one, tabs open as they always did and the
  prompt says why.

If tmux is missing: `brew install tmux` on macOS, `apt install tmux` or
`dnf install tmux` on Linux. Copying to the system clipboard uses `pbcopy`,
`wl-copy`, `xclip` or `xsel`, whichever is present. Over ssh, or without
one of those, tmux sends the copy to the terminal you are typing at (OSC 52),
so it reaches your laptop's clipboard; this needs a terminal that accepts it,
as Ghostty, iTerm2, kitty and WezTerm do.

**Over ssh**, tmux needs a terminfo entry for your `$TERM` before it will
start, and a terminal that ships its own — Ghostty, kitty, WezTerm — has none
on the machine you just connected to: every sticky command then fails with
`missing or unsuitable terminal: xterm-ghostty`. Copy the entry over once,
from the machine the terminal runs on:

```sh
infocmp -x xterm-ghostty | ssh that-host -- tic -x -
```

On macOS that entry is not in the system database — it lives inside the
terminal's app bundle — so `infocmp` needs pointing at it:

```sh
TERMINFO=/Applications/Ghostty.app/Contents/Resources/terminfo \
  infocmp -x xterm-ghostty | ssh that-host -- tic -x -
```

Or run with a `TERM` the remote already has: `TERM=xterm-256color
sticky-chat …`. Or let the terminal do it on connect — Ghostty ships that
and has it off by default, so
`shell-integration-features = cursor,no-sudo,title,ssh-env,ssh-terminfo,path`
in its config turns it on (the setting replaces the whole list, hence the
other defaults spelled out); kitty has `kitten ssh`. Sticky says all of this
when tmux refuses for that reason.

## Install

```sh
uv tool install sticky-chat      # or: pipx install sticky-chat
pip install sticky-chat          # works too; see below
```

That puts `sticky-chat` on your `PATH`, and `sticky` as a shorter name
for the same command.

There are no dependencies to resolve - the program is standard library
only - so `pip` is as good as the others at fetching it. What the first two
add is a virtualenv of their own: a command-line tool installed with `pip`
lands in whichever environment happens to be active, which is a nuisance
when that environment changes or goes away, and on a system Python it is
refused outright.

If you would rather run the source you can inspect and edit:

```sh
git clone https://github.com/hrhodin/sticky-chat ~/Code/sticky-chat
mkdir -p ~/.local/bin
ln -s ~/Code/sticky-chat/bin/sticky-chat ~/.local/bin/sticky-chat
ln -s ~/Code/sticky-chat/bin/sticky      ~/.local/bin/sticky
```

`bin/sticky-chat` runs the checkout directly, so `git pull` is all an
update takes. If `~/.local/bin` is not on your `PATH` yet:

```sh
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc   # or ~/.bashrc
```

Check it with `sticky-chat --version`. To uninstall, remove the command
and `~/.sticky`, which holds the generated config and your notes.

## Quick start

```sh
sticky-chat start ~/my-project
```

It asks two things first — which agent, and what fences it — each on a line
pre-typed with the answer you most likely want, so Enter Enter is the usual
way through:

```
project> ~/my-project
agent>   claude
sandbox> off
```

Above the agent line is the list of what is installed, each with whose it
is: `claude (Anthropic) · gemini (Google) · codex (OpenAI) · shell`. Type
the name alone; the brackets and any spaces are ignored if you type them.

The path is printed rather than asked, because you just typed it. Then one
tmux window opens: the chat pane on the left, the notes sidebar on the
right, 34 columns wide. Drag over something the agent printed, type a note,
press `C-g s` to send every pending note back to the agent.

Answering on the command line skips the line: `--agent codex` settles the
second, `--sandbox docker` the third, both of them together asks nothing.
`--no-ask` takes the defaults in silence, which is what a script wants — and
without a terminal to ask at, nothing is asked anyway, so a key binding and
a login item behave as they always did.

```sh
sticky-chat start ~/my-project -- --dangerously-skip-permissions
sticky-chat new ~/other-project    # a second tab, a second project
sticky-chat                        # re-attach later
```

Arguments after `--` reach the agent unchanged, so `--continue` and
`--resume` work through `sticky-chat start`. Flags sticky does not know go
to the agent even without it; the ones that share a name with sticky's own
need it — codex's `--sandbox` most of all, since sticky's `--sandbox` is the
fence: `sticky codex -- -s danger-full-access`. Notes belong to the conversation, not to
the directory: a second tab on the same project opens an empty sidebar, and
resuming a tab brings its own notes back. `C-g z` zooms the chat pane to
full width; the sidebar keeps running behind it.

`C-g c` asks the same three questions in a pane of its own, the project line
included, starting from the directory the pane is in. **Tab** completes —
directory names, agent names, fence names — once if there is only one,
listing the choices if there are several, and a path that does not exist is
said so with what you typed still on the line to correct. Esc cancels.

### Another agent

```sh
sticky claude ~/my-project         # the same as sticky-chat start, shorter
sticky gemini ~/my-project         # Gemini CLI instead
sticky codex  ~/my-project         # Codex CLI instead
sticky agy    ~/my-project         # Google's Antigravity CLI
sticky shell  ~/my-project         # no agent at all, just a shell
sticky-chat start ~/p --agent generic --agent-cmd aider   # anything else
```

An agent's name in that position picks its profile, unless a directory of
that name is sitting there, which wins. `shell` is the one that is not an
agent: a tab with a shell in it, for reading a log or a test run or a diff.
Notes are taken there the same way, and then go to whichever tab should
see them - press its number in the sidebar, the one tmux shows in the
status line.

An agent that runs out of turns says so and stops. Sticky reads the time it
gave, waits until then plus a few minutes, and sends one word - `continue` -
so a night's work is not lost to a limit that lifted at half past midnight.
Three attempts at most: if three have not got past it, something is wrong
that waiting will not fix. Ask the tab something yourself and the three
start over - a tab that ran out last night should not spend the rest of
its life one strike from the end. The tab shows `⧗` while it waits, the
sidebar says `⧗ sending "continue" in 40 min` on a row of its own with the
hour in the footer beneath it. Click that row to call it off - it stays
there struck out, so you can see what it was going to do and click again to
put it back - or `t` then `cancel` to be rid of it.

Where the agent keeps a transcript, that is what is read rather than the
screen. A notice is a record of its own in there - Claude Code writes
`{"type":"system","level":"notice","content":"Usage limit reached ..."}` -
while a paragraph *about* limits is a message, and no reading of a screen
can tell those two apart: the words are the same, which is how a tab came
to type `continue` at a conversation that was waiting for nothing. Claude
Code also now says `continuing automatically at 4am` and does exactly that,
so where the notice says the agent will carry on by itself, sticky stands
down rather than poking a conversation that is already coming back. An
agent that writes nothing readable - Codex prints its notice and keeps no
transcript we can find - is still read off the screen, by the words and a
clock after them. To have none of it:

```sh
# ~/.sticky/user.conf
set -g @sticky_continue off
```

That takes hold at the next notice, without a reload.

### The lit lines while you read back

Scrolling back in an agent pane lights the rows you have notes on, using
tmux's own search highlighting. That search costs tmux the whole history and
marks every match in it, so it is kept on a leash: only quotes that actually
appear in the last couple of thousand rows are looked for — notes from an
hour ago are not on the screens you are reading, and searching for something
absent is the most expensive search there is — and only as many of them as
the history can afford, newest and still-pending first. A tab that has
printed a couple of hundred thousand lines is left unlit altogether, because
lighting it would cost most of a second with the tmux server blocked, and
every pane in the session draws through that server. The notes are all in
the sidebar either way.

`set -g @sticky_marks off` in `~/.sticky/user.conf` turns the lighting off
entirely.

### Seeing what a tab is running

`C-g j` lists the jobs of the tab you are in, with how long each has run
and what a restart of the tab would do to it; `sticky-chat jobs` prints the
same list. For a tab in a container it looks inside the container, where
everything stops with a restart. For a tab on the host it lists what the
tab started: `stops` for what is on the tab's terminal, `likely stops` for
what the agent started off it, which ends with the agent unless it writes
to a file and ignores the hangup.

Everything that restarts a tab asks first when that list is not empty:
`C-g B` and `C-g b` show it and want a `y`, and the permissions screen
says how many jobs a change to paths would stop. `C-g B` asks every time,
jobs or none, because it also says what you are agreeing to: the folders
the tab will reach in the box and whether it may write to them, the hosts
and repositories its network is held to (or that the network is not
fenced), a GPU that is passed in, and what stays out of reach. A container started
before this existed cannot be told from another one of the same project;
restart that tab once.

What would stop the move is checked in that same window before it asks. An
image that has not been built for this machine yet is offered there, built
while you watch, and the question follows. Anything else is said there and
stays until you press Enter. Whatever sticky says on tmux's message line is
also kept in `~/.sticky/messages.log`, with the time and the command, and
so is the traceback of a move that failed through a fault of sticky's own:
the message line shows one line for a moment, and the file is what to read
or send afterwards.

A rootless podman usually has a range of spare user ids for your account
(`/etc/subuid`, `/etc/subgid`), and an account that comes from a directory
service often has none. It works all the same: every file in the image
becomes yours, and the agent is root inside the box and you, with no more
rights than you have, outside it. Podman has to be told so in its storage
file; sticky checks before a build and writes that line without asking,
saying that it did and in which file, and `sticky-chat sandbox --fix` does
it without a build.

### Programs the image does not have

The image has Python with its headers, git, a C compiler and the agents. An agent that
needs more asks for Debian packages by name, the way it asks for a path:
`sticky-request --pkg cmake --pkg libssl-dev --why …`. They appear in the
`C-g G` review as rows of their own; ticked and applied, the image is
rebuilt with them (a few minutes, shown in the pane) and the tab restarts.
The list is one per machine, in `~/.sticky/sandbox/packages`, because
every project runs in one image, the shared environment image, until it
is given one of its own (below); unticking a row there takes the package out again. `sticky-request --rebuild`
asks for the build alone, for what a newer sticky-chat puts in the image.
You can have it without being asked too: the review always has a row
"build the shared environment image again", which `b` ticks and unticks; it is ticked by
itself when a package is added or taken out, or when one that was approved
is not in the image. While the image builds, the review window stays open
though you click elsewhere, so a stray click does not stop the build. A
Dockerfile you have edited yourself is not touched: the build says which
lines it needs. A namespace tab runs the machine's own programs, so there
is nothing to add to.

With a GPU passed in, the box also gets the driver's `libcuda` under both
of its names, `TRITON_LIBCUDA_PATH` pointing at it, and 8 GB of shared
memory (`/dev/shm`) for data-loader workers, where a container's own 64 MB
ends a training run in "bus error". An agent that needs more asks with
`sticky-request --shm 32g`, answered in the same review, and
`sticky-chat sandbox --shm SIZE` sets it yourself (`default` takes it
back). It is a ceiling for every container tab on the machine, not memory
set aside.

#### A project-specific environment image

Every project runs in the shared environment image, and a package one
project asks for rebuilds it for all of them. A project can be branched
off onto a project-specific environment image instead: in the `C-g G`
review of a container tab, tick the row "give this project a
project-specific environment image" (`o`, or its number) and apply. The
agent can ask for it as well, with `sticky-request --own-image`, alone or
together with `--pkg`.

The project's image is independent of the shared one, not a layer on it.
It has its own tag (`sticky-agent-<hash of the project's path>:latest`),
and its own Dockerfile and package list in
`~/.sticky/sandbox/projects/<hash>/`. It starts as what the shared
environment image is at that moment: the Dockerfile and the list are
copied, and where the shared image is built and holds what its list says,
the first project image is that image under a second name, with nothing
built. From then on the two change apart. Packages and "build the
project-specific environment image again" in that project build only its
image, from its Dockerfile, which is yours to edit and is not replaced by
a newer sticky-chat; a build of the shared environment image changes
neither the project's image nor its list.

Once a project is branched off, every fenced tab for it uses its image:
new tabs, `C-g B`, restarts after a grant, and `resume`. An image named
with `--sandbox-image` still wins. Branching restarts only the tab you
are in; other tabs of the project pick the image up when they next
restart. The list shown before a tab moves into a box names the image
when it is a project-specific one, and `sticky-chat sandbox` lists the
projects that have one.

The review of a branched project has a row "back to the shared
environment image" (`s`) instead, and only then. It restarts the tab on
the shared image; package rows ticked in the same answer are not applied.
Nothing is deleted by switching back: the project's image, Dockerfile and
list are kept, because another tab may still be running in that image,
and branching again gives the project the one it had rather than a new
copy. To be rid of it for good, once no tab runs in it:
`podman rmi sticky-agent-<hash>:latest` (or `docker rmi`) and delete
`~/.sticky/sandbox/projects/<hash>/`; the next branch then starts from
the shared environment image again. Each engine keeps its own store, so
an image built for podman is built again the first time a docker tab
needs it: `sticky-chat sandbox --build docker --sandbox-image
sticky-agent-<hash>:latest`, or the "build it now?" that `C-g B` offers.

### A build that runs out of disk

Rootless podman keeps its images where its storage file says, and sticky
moves that off a network home to `/var/tmp` when it has to. On a shared
machine that is the system's disk and may be nearly full: the build then
ends in "no space left on device". `sticky-chat sandbox --fix DIR` keeps
the images in a directory you name on a local disk with room, and the next
build fills it; the old store is left for you to delete once no tab runs
from it. The build's scratch files go beside the store, not in `/var/tmp`.
Before the first image on a machine you are asked where to keep them,
whatever room there is: Enter keeps them where podman has them, and the
machine's other disks are listed with what they have free.

What the last build printed is kept whole in
`~/.sticky/sandbox/build.log`, since the pane it ran in closes. A package
counts as installed only when the image itself says it holds it: one that
was approved and never built - the build failed, the pane was closed, the
store moved - is shown as approved and not in the image yet, with the
build offered again.

Most of this happens by itself. Before a build sticky deletes the images
its earlier builds replaced (only those, by id) and the scratch a dead
build left; and when the store's disk has under 6 GB free it says so
before starting and lists this machine's other local disks with room, to
pick one by number.

### What commits are signed with

Claude Code ends the commits it writes with `Co-Authored-By: Claude …`,
which a git host lists as a co-author beside you. For fenced Claude tabs
`sticky-chat sandbox --attribution "Supported-by: Claude (Anthropic)"`
puts your wording there instead, which is only text in the message;
`--attribution off` leaves the line out and `--attribution default` gives
Claude Code its own back. You are the author either way. It is set in the
box's own Claude settings, so tabs on the host keep whatever your
`~/.claude/settings.json` says, and commits already made are not changed.

### Stopping what a tab is running

`C-g k` stops everything the tab started and nothing the tab is: the test
run, the build, the dev server that will not come back. The pane's own
process stays, so an agent keeps its conversation and a shell keeps its
history — for the tab itself there is tmux's own `prefix &`. It asks before
it acts, and `sticky-chat kill --list` says what it would stop without
stopping anything.

It exists because Ctrl-C does not always arrive. A terminal sends the
keystroke to the pane's *foreground process group*, and a runaway three
levels down often sits in a group of its own: a script that spawned a `node`
that drives an app, say, where Ctrl-C reaches the script, the script traps
it, and the thing actually burning the afternoon never hears about it. This
goes by parentage instead — everything descended from the pane's process,
deepest first — and then by terminal, which catches a job whose parent has
exited but which still holds the tty. SIGINT first, then SIGTERM for what
traps it, then SIGKILL; what survives all three is named rather than
retried.

One thing it cannot see: a child that detached from the terminal as well as
from its parent — a `setsid`, a daemon — keeps nothing that says which tab
it came from. `--list` shows what can be traced, and the rest is a `pkill`
of yours.

### Carrying on where the agent stopped

The clock above waits out a limit nobody chose. The other half of the same
wish is an agent that stops because it thinks it has finished, and that one
has to be asked for: an agent which says it is done is usually right, and a
tab that argued with it every time would be unusable.

`C-g a` asks for five more turns, and it stacks — press it twice for ten.
`C-g A` asks for all of them, until you say otherwise, and pressing it again
is how you stop. A count rather than a switch, because the honest version of
"keep going" is "keep going for a while and then let me look"; the switch is
there for the times when you know it is an hour of work and you are going to
bed. The sidebar carries `↺ carrying on, 5 more times` on its own row and
`↺5` in the footer, so a tab that will start the next turn by itself never
looks like one that has stopped.

Each turn the arm starts costs one from the count, and two things spend the
whole of it early, both on purpose. If the agent's window redraws to exactly
what it was, the word achieved nothing. And if the turn stops printing within
a second — which is what an agent that has exited to a shell and is echoing
your word back looks like — the same. Without those, `C-g A` on a dead pane
would type `continue` into it every few seconds until morning. An agent that
genuinely finishes in under a second had nothing left to do either, so the
arm standing down there is the right answer as well.

`sticky-chat auto --add 20`, `--forever` and `--off` say the same from a
shell, and the count lives on the agent's pane — `tmux show-options -p
@sticky_autocontinue` answers what a tab is about to do, a reload keeps it,
and nothing about it is remembered once the tab closes.

A deadline that falls
while the machine is asleep is not lost - the clock is a wall-clock time,
compared on the first pass after the machine wakes, so it fires then rather
than never.

The tab list at the bottom says which agent is in which tab, one character
in front of the name: `✦` Claude Code, `◆` Codex, `✧` Gemini, `▲` Antigravity,
`$` a shell, `•` anything else. The mark is highlighted while a tab is
waiting to be read - it printed something and then went quiet, which is
the only definition of "finished" that holds for every agent - and looking
at the tab clears it.

If a tab marks itself and you cannot see why, `sticky log <file>` records
what each sidebar decided and the rows that changed to make it decide that.
It takes effect at once, needs no reload, and `sticky log --off` stops it.

Tabs with no agent in them - shells, and any window you made in this session
yourself - get a row of their own beneath, labelled `other`. It is there
only while something is on it, so a session of nothing but agent tabs has
the one row it always had.

Nothing else you touch changes with the agent - the same keys, the same
sidebar, the same send. What changes is only what the agent itself can be
asked for:

| agent | reopens the same conversation | `C-g F` forks it |
|---|---|---|
| Claude Code | yes - sticky names the conversation when it starts it | yes |
| Gemini CLI | yes, once sticky has read the id out of its transcript | no, Gemini has no branch command |
| Codex CLI | yes, once sticky has read the id out of its transcript | yes |
| Antigravity CLI (`agy`) | yes, once sticky has read the id off its own file | no, no branch command yet |
| anything else | no; the tab comes back, the conversation starts fresh | no |

## Taking a note

- **Mouse**: drag across any output in the left pane. Releasing opens a
  prompt; type the note and press Enter.
- **Keyboard**: scroll up with the wheel or `C-g [`, press `v` to start a
  selection, move, then press `N`.
- **Shell**: `echo "some text" | sticky-chat add --note "why is this here"`

Scrolled back, the status line counts what has arrived while you were
reading — `↓ 37 new output rows below`, highlighted, clearing when you
return to the bottom.

Scrolled back, any ordinary key gets you out again: typing a letter leaves
the scroll and the letter arrives at the agent, which is what pressing it
meant.

In the prompt, **Enter** saves and **Ctrl-U** clears the line. **Ctrl-S** or **Alt-Enter** saves the note
and sends the whole batch to the agent without going via the sidebar; press
Enter in the chat pane as you would after `C-g s`. **Ctrl-C** — or ⌘C, with
the terminal set up as [below](#command-c-on-a-mac) — copies the selected text to the system clipboard and
closes without making a note. **Esc** on an empty note cancels it; Esc
after typing keeps what you wrote, struck through in the sidebar — click
its `x` to bring it back. Esc or Ctrl-C while editing an existing note
leaves it as it was.

**Clicking anywhere else** finishes the note too: what you had typed is
saved, and an untouched prompt is taken back rather than left as a blank
row.

## Sending notes

Saving a note hands you to the sidebar, so `s` sends it and `S` sends it
without waiting — the keys are under your fingers already. Sending pastes
every pending note into the agent's prompt as one block, leaves copy mode if
you were reading back, and puts you at the agent's prompt where the answer is
about to appear, so Enter is the next key. From the chat pane the same two are `C-g s` and
`C-g S`. A single-line quote becomes

```
cannot find module - is this the vendored copy or the npm one?
```

and a multi-line quote becomes

```
> error: cannot find module
>     at line 42
- which of these two fails first?
```

Notes go out in the order they appear in the pane, separated by blank
lines; struck-out notes and notes with no text are left out. Sent notes
stay in the sidebar, grey and marked `✓`, so you can see what you have
already asked about.

If the paste never made it — you cleared the prompt instead of pressing
Enter — press `C-g u`, or `u` in the sidebar, to put the last batch back to
pending. Sending never deletes anything; it only changes status.
`sticky-chat commit --send` presses Enter for you.

## Keys

The prefix is `C-g`. Your own
tmux keeps whatever prefix you configured.

| key | what it does |
|---|---|
| `C-g s` | paste every pending note into the prompt; you press Enter |
| `C-g S` | the same, and press Enter for you |
| `C-g u` | unmark the last batch: pending again, not taken back (`C-g U`) |
| `C-g c` | new tab: asks for the project, then which agent (`C-g t`) |
| `C-g C` | the same, but the tab gets a window taller than the terminal |
| `C-g F` | fork this conversation into a new tab |
| `C-g o` | reopen a closed tab: lists what is remembered, a number picks |
| `C-g ,`, or double-click the tab you are in | rename the tab; the name comes back with it on resume, and an empty one puts the project's back |
| `C-g B` `C-g b` | box this tab in a container, or take it back out |
| `C-g G` | review what this tab's fenced agent has asked for and answer it, or let it read one more folder: restarts the tab behind the same fence |
| `C-g a` `C-g A` | carry on for five more turns (stacks), or until told otherwise |
| `C-g j` | list what the tab is running, and what a restart would stop |
| `C-g k` | stop what the tab is running — not the tab |
| `C-c`, `y`, `M-c` in copy mode | copy the selection to the clipboard; ⌘C sends `M-c` with one line of terminal config |
| `C-g 1`-`C-g 9` in the sidebar | send the pending notes to that tab instead of this one |
| `C-g r` | reload: rewrite the config, restart the sidebars (`C-g R`) |
| `C-g L` | print the pending notes into the pane |
| `C-g n` `C-g w` | next tab, choose a tab |
| `C-g z` `C-g d` | zoom the pane, detach (stop looking; nothing stops) |
| `C-g C-z` | put sticky itself in the background; `fg` brings it back. A bare `C-z` in an agent tab is caught, since the agent would pause with no shell to resume it |
| `C-g Q` | quit: close every window and stop the agent sessions |
| `C-g [` | scroll back through the output |
| `alt`-drag | let the drag through to a program that wants the mouse itself |

Over the chat pane, drag with the mouse to note a selection, or press `N`
in copy mode. **Selecting does not copy**: the system clipboard is only
reached when you ask, with Ctrl-C (or `y`, or ⌘C set up as below) on the
live selection, which stays highlighted. Ctrl-C in the note prompt copies
and closes without saving anything.

**Middle-click pastes** the last selection, the way it does in an X11
terminal: mark something, middle-click, it appears at the prompt. Under tmux
the mark belongs to tmux rather than to your terminal, so there is no X11
PRIMARY selection involved — what middle-click pastes is tmux's own buffer,
which every selection here fills without touching the clipboard. It works the same on macOS, where
there is no PRIMARY at all. A pane that draws its own screen still gets the
click, since an agent with mouse reporting on has its own idea about button
two, and the sidebar is never pasted into, because it reads every character
as a command. (Selecting in another application and middle-clicking here
needs the real PRIMARY selection, which sticky does not read — the buffer is
tmux's own.)

In the sidebar, any character it has no use for is forwarded to the chat
pane, so you can start typing with your eye still on the notes — and digits
are among them. `C-g 1`-`9` is what hands the pending batch to another tab;
a bare digit types. It used to be the bare digit that sent, which is a trap:
type a message with a `2` in it while the sidebar has focus and the batch
goes into another conversation, silently and with nothing asked. Outside the
sidebar `C-g <digit>` still selects that window, the way tmux has always
done.

### Command-C on a Mac

Command is not a modifier tmux can ever see: macOS terminals consume it and
turn it into an action of their own, so ⌘C copies the *terminal's*
selection — and under tmux there is no terminal selection, because the drag
belonged to tmux. What a terminal can do is send something instead, and
sticky binds what it sends. One line of terminal config:

```sh
# Ghostty: ~/Library/Application Support/com.mitchellh.ghostty/config
keybind = cmd+c=text:\x1bc
```

In iTerm2 the same thing is Settings → Keys → Key Bindings, ⌘C → *Send
Escape Sequence*, with `c` as the sequence. Terminal.app cannot remap ⌘C at
all, so there Ctrl-C and `y` are what you have.

That sends Esc-c, which arrives as `M-c`, and sticky binds `M-c` to copy
wherever a selection can be copied: the live selection in copy mode, and
the quote in the note prompt, where it does what Ctrl-C does there. Outside
those it is handed to the agent untouched, so taking the key costs nothing.
The trade-off is the one you are asking for: ⌘C stops copying the
terminal's own selection, which under tmux there never is.

An agent can ask for the mouse. Claude Code does while it draws its
multi-agent view — the one with `← for agents` in the footer and things
you click — on the alternate screen, so that those things *are* clickable.
Dragging over that pane is the one gesture this whole program is about, so
sticky keeps it: a drag still marks, whatever the agent asked for. Only the
drag, though — a **click** is still the agent's, so what it drew to be
clicked stays clickable, and **alt**-drag lets a drag through untouched,
for a program with its own scrollbars or its own selection. That last one is
not about agents: it applies wherever something has asked for the mouse.

tmux's own pane gestures — `ctrl`-drag to pull a new pane out where you
drag, `alt`-drag to move one about — are not offered inside a sticky window.
It is an agent and its sidebar, and there is nowhere in that for a third
pane to go: a stray one lands as a floating box drawn over the agent, three
columns wide and impossible to account for. In any other pane both gestures
are tmux's own, untouched.

It is a mode of the agent's rather than a setting of sticky's, so it goes
when you leave that view. Two things behave differently while it is up, both
the agent's doing. The wheel scrolls what the agent draws rather than
entering copy mode — and if you were already in copy mode when the agent
took the screen, the wheel leaves the mode and goes back to it, since an
alternate screen has no scrollback to scroll and the view you were reaching
for is the agent's. And notes above what is on screen stay in the band until
the pane comes back to the normal buffer; the footer's `↑ N above` is
counting them.

Scrolled back, the lines you have already annotated are lit. Copy mode is
the one place tmux will paint over a pane's own output — it colours the
matches of a search — so entering it sets the search to what your newest
notes quote. Quiet on purpose: it is there to be recognised out of the
corner of an eye rather than read. Only the eight most recent, and only
their first forty characters, because that search runs inside the tmux
server and every pane waits while it does.

A search also *moves*, which is not what entering copy mode meant, so both
halves of where you were are put back afterwards: the view and the cursor
inside it. And while a selection is being made, nothing is painted at all —
a cursor that jumps with an anchor down takes everything between the two
with it, which is how reaching for three words got you the afternoon. To
have none of it, `set -g @sticky_marks off` in `~/.sticky/user.conf`.

Inside the sidebar the letters work on their own, without the prefix:

| key | what it does |
|---|---|
| `s` `u` `F` | send, unmark, fork — as above |
| `t` | send later: asks when, filled in with the reset time the agent printed; `cancel` calls one off |
| `↑` `↓` or `k` `j` | move the cursor from note to note |
| `PgUp` `PgDn` `Home` `End` | a screenful, the first note, the last |
| `Enter` | edit the note under the cursor |
| `space` | scroll the chat pane to the text that note came from |
| `x` | strike the note out; again brings it back — the cursored note's `[x]` is drawn bold |
| `Esc` `g` `G` | drop the cursor, back to the live map |
| `Tab` `>` `<` | next tab, next tab, previous tab |
| wheel | page back through every note in this conversation |
| click `sticky` | bottom left of the status line: cross to the sidebar, and click again to cross back |
| `r` | re-read the notes file |
| `?` or `h` | the help panel; any key goes back |
| `q` | close the sidebar |
| any other letter | goes to the chat pane, which takes the focus with it — start typing a message with your eye on the notes |

The list scrolls to follow the cursor; the wheel pans it freely and the
next arrow key snaps the cursor back. Striking out is reversible, and
`sticky-chat rm <id>` is the only thing that deletes a note.

With the mouse: **single click** a note and the chat pane scrolls to the
text it came from, centered, unless it is already on screen. **Double
click** to edit it — the prompt starts from its current text, and changing a
note that was already sent puts it back to pending. Clicking the `[x]` at
its right edge strikes it out; clicking again brings it back. Dragging inside
the sidebar selects text and leaves the selection standing until `Esc` or
`q`.

## The sidebar

The lower part is a map of the chat pane: each note sits on the row its
text is on, with a marker spanning the rows it covers, and reads
`- your note` under a dimmed copy of the quoted line, or `✓ your note` once
sent. Yellow means pending, grey means sent, orange means the text has
changed enough that the position shown is a guess.

Above that, over a rule, is a dense list of the notes *above* what you can
see — whatever has scrolled off the top, nearest one at the bottom. It says `↑ N more` on its top row
when the list is truncated.

A note whose row belongs to a pane that has gone — anything taken before a
resume — cannot be compared with this screen at all, so those are listed
above everything that does have a row here, ordered by the pane they were
taken in and then by their row in it. Within one pane that row is still
exact, which matters because going back to annotate something further up
makes a later note that belongs earlier. Across panes there is nothing to
compare but the clock, so the panes go in the order they began — and a note
old enough that no pane was recorded for it has no position at all, so it
goes by its clock too.

There is one list and it is above, whatever the reason a note is not on a
row: its text has scrolled off the top, its text is further down than the
screen reaches, the sidebar has no room for its row, or it was taken in a
pane that has since gone and its row means nothing here. Ordered by
position where that still means something in this pane, and by when it was
taken where it does not. There used to be a second band at the foot for the
notes whose text was past the bottom edge, which meant guessing which side
of you an unplaceable note fell on — by time, since an agent appends — and
sizing two bands against each other. The list above was in the same order
anyway.

The bottom row is the footer: what is pending, `↑` how many notes are above
the screen, `u unmark` once anything has been sent, and `? help`. While anything is pending, the row above reads
`s submits · C-g s from the chat pane`. The status line at the very bottom of the
window carries `s`, `c`, `n`, `w` and `d`, and the sidebar shows the full
help panel until you take your first note.

Scroll the wheel over the sidebar and the upper list pages back through
every note you have taken in this conversation, no longer tied to anything
on screen. `g` or `Esc` returns to the live map. While you are scrolled
back the map is frozen, so nothing moves under you.

## Commands

| command | effect |
|---|---|
| `sticky-chat start [dir] [-- agent args]` | open an agent + sidebar window |
| `sticky-chat new [dir]` | another window for another project |
| `sticky-chat` / `sticky-chat attach` | re-attach to what is running |
| `sticky-chat list [--all]` | show pending notes, or all of them |
| `sticky-chat commit [--no-paste] [--send] [--quiet]` | render, paste, mark sent |
| `sticky-chat commit --at WHEN` | send later: `4h`, `90m`, `00:32`, `2026-09-16 00:32`, or `cancel` |
| `sticky-chat uncommit [id…] [--all]` | mark sent notes pending again; default is the last batch |
| `sticky-chat fork` | branch the conversation into a new tab |
| `sticky-chat sandbox [--build [HOW]] [--set off\|docker\|podman\|bwrap]` | what fences an agent tab, build the image for an engine, change the default |
| `sticky-chat refence --sandbox off\|docker\|podman\|bwrap` | move a running tab into a box, or out of one |
| `sticky-chat grant PATH [--write] [--revoke]` | let a project's fenced agent reach another folder, and restart the tab you are in so it does; no path lists what is granted |
| `sticky-chat auto [--add N] [--forever] [--off]` | say `continue` when the agent stops of its own accord |
| `sticky-chat kill [--list]` | stop everything the tab started, keeping the tab |
| `sticky-chat restore` | reopen a sidebar you closed |
| `sticky-chat reload` | rewrite the config and restart every sidebar |
| `sticky-chat quit` | close every window and stop the agents in them |
| `sticky-chat resume [--all] [--yes]` | reopen the tabs that were open last time; `--all` goes further back |
| `sticky-chat add --note "…"` | make a note from text on stdin |
| `sticky-chat rm <id>` | delete one note |
| `sticky-chat clear [--committed]` | delete every note, or only the sent ones |
| `sticky-chat log [file]` / `--off` | record what the sidebars decide, and why; `log` alone says where it is going |

`note`, `sidebar`, `click`, `place`, `fit`, `marks` and `trace` also exist,
driven by the key bindings and tmux hooks rather than typed by hand. With no subcommand,
`sticky-chat` joins the session already running, or starts one in the
current directory.

Flags on `start` and `new`:

| flag | effect |
|---|---|
| `--sidebar-width N` | columns for the sidebar (default 34) |
| `--agent NAME` | which agent profile: `claude`, `gemini`, `codex`, `generic` |
| `--agent-cmd CMD` | launch something other than the profile's command |
| `--local` | keep notes in the project, not in `~/.sticky` |
| `--detach` | create the window without attaching to it |
| `--menus` | let Claude open multiple-choice question menus |
| `--virtual-rows N` | give the agent a window N rows tall, taller than the terminal |

Claude profile includes `claude --disallowedTools AskUserQuestion`, so Claude answers in prose
instead of opening a menu.

## Forking a conversation

`C-g F`, `F` in the sidebar, or `sticky-chat fork` opens a second tab on
the same project, i.e., running `claude --continue --fork-session` with the first
tab's arguments repeated. The agent replays the conversation into a new
session id, so you get two lines of enquiry from the same context, side by
side.

The fork gets its own copy of the notes that were still pending, under its
own session id. From then on the two tabs are independent:
asking a question in the fork does not mark it answered in the original,
and notes taken in one do not appear in the other. Carried notes keep their
text and their quotes, so `C-g s` sends them with full context; whether
they line up with a row depends on the replayed transcript still holding
the text they came from, and where it does not they are listed above the
rule instead.

`--continue` reads the transcript the agent writes to disk as each exchange
completes, so a fork carries every finished turn but not one still being
written. If the agent is mid-answer, wait for it to land before forking.

## Detaching, and stopping

**`C-g d` detaches.** That means you stop looking at sticky, not that
anything stops. The tmux server keeps running in the background with every
tab in it: the agent carries on, mid-task included, and your notes stay
where they are. You are simply returned to the shell you started from.
Closing the terminal window does exactly the same thing — a session cannot
be lost by shutting a window on it.

Come back to all of it with:

```sh
sticky-chat
```

Detaching is the whole session, not one tab. There is no way to detach a
single tab, because a tab is not a thing you are attached to — it is a
window inside the session you are attached to.

To actually stop — close all the windows and end the agent sessions:

```sh
sticky-chat quit          # or C-g Q
```

It names the projects it is about to close and waits for a yes. Nothing is
lost: your notes are files, and every tab is recorded, so

```sh
sticky-chat resume
```

brings back exactly the set that was open when you quit — and a reboot, a
crash or a lid closed on a Friday comes back the same way, because none of
this depends on having quit properly.

## Coming back after a restart

A reboot takes the tmux server with it, but not your work. Sticky records session ids and remembers what it would take to reopen it: the project,
the command line, the note store, the sidebar width. Afterwards:

```sh
sticky-chat resume
```

What comes back is the last set that was open, not every tab you have ever
had. Nobody records the moment a machine reboots, so it is worked out from
what is already written down: a sidebar stamps its record every minute
while it runs, so the tabs that stopped together are the ones stamped
within a heartbeat of each other, and one you closed at lunchtime is hours
behind them. A clean `sticky-chat quit` is the same question with the same
answer.

They come back in the order they sat in, left to right, not the order they
were last used — a tab remembers its own number while it runs, so the one
you reach for by pressing `4` in the sidebar is the one that was there
before. A tab remembered from before this was written down has no number
kept for it and comes back after the ones that do, oldest first.

The set is named and taken as a set, the way it went away:

```
sticky: 3 tabs were open 7h ago: sticky-chat, notes-api and 1 more. Reopen
them, or p to go through them one at a time? [y/n/p]
```

`p` asks about each one in turn, and says what its letters do before it
starts — `y` reopens it, `n` skips it, `a` reopens all the rest, `q` stops.
`--yes` asks nothing, which is what a login item would use. Running
`sticky-chat` with nothing running offers the same set in one line.

To reach further back there is `--all`, which goes through every tab ever
opened, one at a time, and `C-g o` (`sticky-chat reopen`), which lists them
newest first and puts one back.

A tab is remembered until you say otherwise. If some have gone untouched
for a year, `resume --all` offers once to forget them. Should a
conversation itself be gone, the tab still opens on the same project with a
fresh one, and says so.

## Keeping the agent inside a fence

An agent run with `--dangerously-skip-permissions` can do anything you can:
read every file you own, change them, delete them. A tab can put a fence
around it, and the fence does not get in sticky's way — sticky reads the
*terminal*, not the agent, so a fenced agent still gets its notes taken.

Every way of opening a tab asks for it: `C-g c` on the third line, under the
project and the agent, and `sticky-chat start` on the same line with the
project already settled.

```
project> ~/Code/thing
agent>   claude
sandbox> docker
```

`off` runs the agent on your disk as you, which is what every tab did before
this existed. `docker` and `podman` run it in a container that has this
project bind mounted at its own path and nothing else of yours: no other
repository, no `~/.ssh`, no browser profile, no disk to delete. The two are
the same fence through different engines — the same image, the same mounts,
the same tab — and a machine with both offered is offered both. On Linux there
is a fourth answer, `bwrap`, described below. What you answer is remembered
and is what the next prompt opens on, wherever you press the key; until you
have answered once it opens on the fence the tab you pressed it in is running
behind. `--sandbox off|docker|podman|bwrap` says it without the prompt, and
`sticky-chat sandbox --set podman` changes the default without opening a tab.

**Fenced by default, where a fence can be had.** Until you have answered,
a tab opens behind podman if this machine can run it, else docker,
and on the host if it can run neither (it says so). `sticky-chat sandbox
--set off` turns that off, and any other answer is remembered the same way.
`bwrap` is never chosen for you; name it to use it.

The image holds Claude Code and Codex. Neither updates itself in there;
`sticky-chat sandbox --build` is the update, and fetches both again the
first time it is run on a given day. The recipe follows sticky until you
edit it: an untouched `~/.sticky/sandbox/Dockerfile` is replaced when a
newer sticky has a newer one, an edited one is never touched.

The first tab that asks a given engine for a container needs an image, and
building one takes minutes and a base image downloaded — so it asks first,
and Enter means yes; `n` opens the tab unfenced. Once per engine: docker and podman keep separate image
stores, so the tag one of them has is not there for the other. It is built
from `~/.sticky/sandbox/Dockerfile`, written the first time and never
rewritten once you have edited it — add the toolchain your projects need to it and run
`sticky-chat sandbox --build`, or `--build podman` to say which store you
mean. `sticky-chat sandbox` on its own says what this machine can run, which
images are built, and where the agent's home is.

It also tries each fence that could open a tab — starts it once around a
throwaway project and checks that a file written inside comes back owned by
you — because a fence can be installed, answering and built and still not
hold a tab. One that will not start is traced to the setting behind it where
that can be read: on Ubuntu 24.04, for instance, `bwrap` is refused by
AppArmor's rule about user namespaces, which is an administrator's to change,
and it says so rather than leaving you with "Permission denied".

A build that stops at step 2 saying `setgroups 65534 failed — Operation not
permitted` is apt trying to drop privileges inside a rootless container whose
uid map has one id in it, which is what a podman with no `/etc/subuid` ranges
gives you. The current Dockerfile tells apt to fetch as root and gets through
it; a `~/.sticky/sandbox/Dockerfile` written by an older version does not, so
delete it (it is rewritten) or add the line yourself:

```dockerfile
RUN echo 'APT::Sandbox::User "root";' > /etc/apt/apt.conf.d/00no-sandbox
```

A build that gets through `apt-get install` and then stops at `committing
container … permission denied` is podman keeping its images in a home that is
on a network filesystem (NFS, CephFS): it masks every mode there, a package's
`chmod` fails against the mask, and the layer cannot be read back.
`sticky-chat sandbox` says so on podman's line, and sticky asks before it
builds: Enter moves the store to a local disk (`/var/tmp`, else `/tmp`),
and `n` leaves it and builds nothing. `sticky-chat sandbox --fix` does the
same without a build. An account with one user id and a store that is
already on a local disk is not asked about: the one line it needs is
written before the build, and said. Either way it writes the storage file
podman reads. The file that was there the first time is kept as
`storage.conf.before-sticky`; once that copy exists it is left as it is,
and a later write replaces `storage.conf` itself, with anything you have
changed in it since. No image is deleted. By hand it is:

```sh
conf="${XDG_CONFIG_HOME:-$HOME/.config}/containers"
mkdir -p "$conf"
printf '[storage]\ndriver = "overlay"\ngraphroot = "/var/tmp/%s-containers"\n[storage.options.overlay]\nignore_chown_errors = "true"\n' \
  "$USER" > "$conf/storage.conf"
podman system reset -f                    # only if podman ignores the file
```

The last line is for an account with no subuid range, which is the usual
company for a network home: with one uid to give, a base image's files owned
by anybody but root cannot be unpacked (`potentially insufficient UIDs or
GIDs … lchown /etc/gshadow: invalid argument`) unless podman is told to let
those chowns go. It does no harm where there is a range.

`$XDG_CONFIG_HOME` and not `~/.config`, because a managed machine may have
moved it, and a setting in the usual place is then one podman never reads;
`sticky-chat sandbox` names the file podman actually uses.

A failed build leaves the base image it pulled in that engine's store and
nothing else; `podman image prune` or `docker image prune` clears what it got
through, and the next build picks up from what is left.

**What is in the image.** Node 22, `git`, `ripgrep`, `curl`, `less`,
`procps`, `python3` with its headers and `venv`, a C compiler, Claude Code
and Codex installed from npm,
and a user account with your own uid and gid so that what it writes into the
project belongs to you and an agent that refuses to skip permission prompts
as root will start. About 1 GB on disk. What is *not* in it is your
project's toolchain: a Rust or a Go project wants its compiler added to
the Dockerfile.

On an Ubuntu or Debian host the image is built on the host's own release
(`ubuntu:24.04` on an Ubuntu 24.04), and on anything else on Debian 12. That
is so programs built on the host run inside: a Python environment on a shared
drive is a link to the host's `python3`, and on an older C library it stops
at `GLIBC_2.38 not found`. Grant the environment's folder and it runs. An
image built before this is still the old base: delete
`~/.sticky/sandbox/Dockerfile` and run `sticky-chat sandbox --build`.

**The GPU.** On a Linux machine with an NVIDIA card a fenced tab can use it:
sticky passes the `/dev/nvidia*` device files and mounts the host driver's
libraries and `nvidia-smi` read-only. No NVIDIA container toolkit and no
administrator is needed, and `sticky-chat sandbox` says when it is done.
What the container still cannot see is other processes: `nvidia-smi` inside
shows the card's load and memory with an empty process list. And what an
agent starts inside ends with the tab's container, which a `grant` or
`C-g B` restarts - a long training run belongs in a tab you will not be
moving.

**The GPU on Windows (WSL2): experimental.** Written from Microsoft's,
NVIDIA's and Docker's documentation and never run on real hardware - there
was no Windows machine with a card to try it on. Under WSL2 there are no
`/dev/nvidia*` files; the card is `/dev/dxg` and the driver's libraries are
under `/usr/lib/wsl`. Where both are there, sticky tries, in order: the
NVIDIA Container Toolkit if the engine has it (`--gpus all` for Docker
Desktop or a docker that lists an `nvidia` runtime; `--device
nvidia.com/gpu=all` for podman when a CDI spec in `/etc/cdi` or
`/var/run/cdi` names it); otherwise by hand, passing `/dev/dxg`, mounting
`/usr/lib/wsl` read-only and putting `/usr/lib/wsl/lib` on
`LD_LIBRARY_PATH` - which by the one public report shows the card in
`nvidia-smi` and may not be enough for CUDA, so install the toolkit if it
matters. The `bwrap` fence gets `/dev/dxg` alone. `sticky-chat sandbox` says
which route a fence took in its "GPU access (EXPERIMENTAL on WSL2 ...)"
line, and its "tested just now" line starts a container with those very
arguments. If a route keeps tabs from opening, `STICKY_WSL_GPU=off` in the
environment sticky is started from passes nothing, and `STICKY_WSL_GPU=manual`
skips the toolkit.

sticky ships the recipe, not the image: no registry, nothing pulled, and the
twenty lines that make the thing an agent runs inside are a file you can
read and change. The account inside has to carry your uid, which an image
built somewhere else cannot know, and the toolchain is yours rather than
ours — both point the same way.

**How a container tab is still a tmux tab.** tmux starts `docker run -it …`
(or `podman run -it …`) as the tab's command, the client hands the
container's stdio to that pane's terminal, and the agent draws into the pane
exactly as it did before.
tmux, sticky, the sidebar, the notes and the placer all stay on your
machine. Only the agent is inside.

Three details make it fit rather than merely run:

*The project is at the same path inside.* `/Users/you/Code/thing` is mounted
onto `/Users/you/Code/thing`, not onto `/workspace`, so every path either
side names is the same path — including the directory the agent files its
transcript under, which is named after the project's own path.

*The home comes back out.* The container's home is `~/.sticky/sandbox/claude`
on your machine, so the login survives the container and the transcript the
sidebar reads — the record that says the agent has run out of turns — is a
file sticky can open without entering the container. That is also what makes
`continue` work in a fenced tab. One home for both engines, because both of
them are made to run as you: the login you gave in a docker tab is the login
a podman tab starts with.

*Logging in happens once, inside.* Your host login lives in the macOS
Keychain, which a Linux container cannot read, so the first fenced tab shows
Claude Code's own sign-in and keeps it in that home. `ANTHROPIC_API_KEY` or
`CLAUDE_CODE_OAUTH_TOKEN` in your environment is passed through instead, if
you work that way.

Everything else about the tab carries on working: the conversation id goes
on the agent's half of the command line and never onto `docker run`, and a
sandboxed tab is remembered as sandboxed, so `resume` and `C-g o` bring it
back in its container.

### Boxing a tab you are already in

`C-g B` moves the tab you are in into the sandbox new tabs open in (or, with
none chosen, the first one this machine can run); `C-g b` brings it back
out. Nothing around it moves: the same window in the same place, the same
sidebar, the same notes in the same store, the same conversation. tmux
respawns the pane rather than opening a tab, which is what keeps the pane and
everything hung off it.

What does not survive is the agent's process. There is no moving a running
one into a container, so it restarts, resumes and replays the conversation
onto a fresh screen — a turn in flight is interrupted, and the notes
re-place themselves against the replay exactly as they do after `resume`.

The conversation is carried across first. It lives in
`~/.claude/projects/<project>/<id>.jsonl`, and the container's home is a
different home, so without the copy `--resume` would come back as a brand-new
conversation wearing the old notes. Because the project is mounted at its own
path the directory name is identical on both sides, so it is a copy and
nothing more; newer wins, so an hour spent in the box comes back out with
you. A tab whose conversation has no id written down — a bare `--continue`,
or an agent that keeps its history in a database — refuses to move rather
than arrive empty, and says so; `--anyway` moves it and starts fresh.

Before anything is killed sticky checks that the fence can be had, that the
image is built, and that the agent's own program exists inside it — a pane
respawned on a command that is not there would take the window and the
sidebar with it. None of those three stop the tab; they leave it running and
say what to do. The move itself never builds an image: a keystroke should
not go quiet for three minutes. A missing image is said in the window the
key opens, with "build it now?"; `y` builds it there, where you can watch,
and anything else leaves the tab where it is. `sticky-chat sandbox --build`
is the same build from a shell.

Unboxing takes the container with it, so boxing and unboxing all afternoon
leaves one container and not a pile of them.

### One more folder

A fence holds the project and nothing else, and what an agent needs beyond
it is usually found out halfway through: the dataset on the shared drive, the
checkout next door. `sticky-chat grant PATH` lets it in — read-only, or
`--write` — and `C-g G` asks for the path from inside the tab:

```sh
sticky-chat grant /vol/data/experiment-7          # read-only
sticky-chat grant ~/Code/shared-lib --write
sticky-chat grant                                 # what this project holds
sticky-chat grant /vol/data/experiment-7 --revoke
```

Only what you name: granting `/vol/data/experiment-7` leaves the rest of
`/vol/data` as absent as it was. The path appears inside at its own path, in
every fence, so nothing either side says about it has to be translated.

It is remembered for the project, not the tab, so the next tab opened on the
project and the same tab after `resume` have it too. `--allow-read PATH` and
`--allow-write PATH` on `start` and `new` are the same grant said at the
door.

**The agent can ask.** A fenced agent finds a `sticky-request` command on
its PATH (at `/sticky/sticky-request` in a `bwrap` tab) and a note saying
what it is for, so on meeting a missing drive it
asks instead of telling you to start it somewhere else. Everything in one
command, because each answer restarts the tab:

```sh
# inside the fence
sticky-request /vol/data/exp-7 /vol/envs/tea --write /vol/runs --why training data, the env, and checkpoints
```

Nothing is granted by asking. The review opens by itself in the tab the
agent asked from, once per request, and the request stays at the foot of the
sidebar until it is answered. `C-g G` opens the same screen at any time: it
is where a project's permissions are changed, asked or not.

Every row has a number and a box:

- **asked for** - one row per place, ticked. A link and what it leads to
  are on the same row (`/media/default/x  = symlink to
  /media/internal/nvme/x`); the same directory asked for under two names is
  one row with the stronger permission; a path another row covers is not
  listed. Untick what you do not want to give.
- **reached by links inside those** - not ticked. The whole tree is
  searched, with a running count; Ctrl-C stops the search and the screen
  then says the list may be short.

- **granted now** - what the project already holds, ticked, under
  everything that is new. Untick one to take it back.

What is new comes first, so `y` on the screen as it opens gives what was
asked for and keeps the rest as it is: what is held stays held, and what
was refused before stays refused. The `y` line counts it (`2 new, 5 kept`).

Ten rows at a time, fewer in a short pane; `m` shows the next.

| answer | what it does |
|---|---|
| a number, then Enter | tick or untick that row: `12` for row 12, `3 11 14` for several, `2-5` for a range |
| `y` | apply what is ticked |
| `a` | tick everything and apply |
| `r` | apply, with what is new read-only |
| `p` | add a path of your own to the list |
| `c` | one folder in place of the rows under it: shown when two or more paths not granted yet share a folder, which comes filled in for you to make deeper or shallower |
| `n`, `q`, Esc | change nothing; a waiting request is dropped |
| Enter | nothing yet; it stays waiting |

An answer is typed and entered, and only an exact one counts: the review
can open while you are typing to the agent, and a sentence that begins with
`y` is told it is not an answer. A change restarts the tab, which stops
whatever the agent had running in it; the screen says so.

Afterwards the agent's input box is filled in, not sent, with what happened:
what it now has and with what permission, what was taken back, what was not
approved. It is yours to send or edit.

In a container the asking command and the note that tells the agent about
it are not in the agent's home: they are mounted read-only from
`~/.sticky/sandbox/tools` (`/usr/local/bin/sticky-request`, and
`/etc/claude-code/CLAUDE.md` for Claude Code), so the agent cannot change
them and the host writes nothing into a directory the agent arranges.

### Fencing the network

A fence holds files; what an agent can read it can still send anywhere. So
the network of a container tab is fenced as well, by default
(`sticky-chat sandbox --net off` leaves it open, `--net on` fences it
again; tabs already open keep what they have):

- the container is started with **no network at all**. One socket in it
  leads to a small proxy sticky runs on the host, which lets through only
  what the project's list names. Programs inside reach it as an ordinary
  proxy (`HTTPS_PROXY`), so anything that honours proxy settings works and
  anything that does not has no network;
- a new list holds what the tab's agent needs for its own service -
  Anthropic's hosts for Claude Code, OpenAI's for Codex, nothing for any
  other agent - and nothing else. There is one list per project and agent;
- **git goes through a relay**: `github.com`, `gitlab.com`, `bitbucket.org`
  and `codeberg.org` URLs work unchanged, but only for repositories on the
  list, with fetching and pushing allowed apart. The relay logs in on the
  host, with your HTTPS credential if git has one there and with your SSH
  key if not, so a remote that works for you outside works inside. Neither
  enters the container;
- **a push is read before it is passed on.** With push approved, the agent
  may create branches and change or delete the ones it created through the
  relay. A push that would change or delete any other branch, or touch a
  tag, is held: git prints what it would do and how to ask, and the ref
  appears on the `C-g G` screen under *tried and refused*. Tick it to
  allow that ref, or the repository's `push any` row to allow everything
  (force, delete, tags) from then on; the agent pushes again. The relay
  cannot tell a forced update from an ordinary one to an existing branch,
  so both are held alike;
- the agent asks the same way it asks for a path:
  `sticky-request --net pypi.org --repo github.com/owner/name --repo-write
  github.com/owner/other --why ...`. The rows appear on the `C-g G` screen
  under **network: allowed now**, **asked for**, and **tried and refused** -
  the last is every destination that was turned away in the past hour, so a
  host nobody thought to ask for is one tick away. A network change takes
  effect at once and restarts nothing.

A `bwrap` tab is fenced the same way: no network of its own, the same
socket and gate, the same list and screen. Its tools are bound read-only
at `/sticky`, and the note over the file in the agent's home, so there too
the host writes nothing into that home. None of this has been run on a
machine where bubblewrap works; `bwrap` stays unproven.

The image has to have `python3` (a current one does; `sticky-chat sandbox
--build` if not). What it does not do: it sees host names, not URLs, so an
allowed host that serves many sites serves all of them; and it is a list of
where data may go, not of what may be sent there.

**Links.** A granted path that is a link has two names, and both go in: the
one you granted and the one it really is, each at its own path - a Python
environment granted as `/media/default/…/.venv` records
`/media/internal/nvme/…/.venv` inside itself. Links *inside* a granted
folder that lead elsewhere are looked for, to any depth within a couple of
seconds, and listed; they are let in only by `a` or `--links`.

There is no asking at the moment the agent reaches for a file. A
namespace's mounts and a container's volumes are settled when it starts, so
the tab is restarted behind the same fence with the list applied: the same
window, sidebar, notes and conversation, resumed — and a turn in flight
interrupted, exactly as `C-g B` does. Run from a shell outside tmux it only
writes the list down. `sticky-chat refence --sandbox <fence> --again` is the
restart on its own.

`--sandbox-arg` is the escape hatch, repeatable, for anything a grant does
not say — a mount at a different path, another variable:

```sh
sticky-chat start ~/Code/thing --sandbox docker \
  --sandbox-arg=-v "--sandbox-arg=$HOME/.gitconfig:/home/agent/.gitconfig:ro"
```

Written with `=`, because a value that starts with a dash is a flag to
anything that reads a command line, `--sandbox-arg` included.

**Linux and Windows.** The same, with two details. On Linux the uid in the
image is doing real work — a bind mount there keeps the host's ownership, so
a container running as anybody else leaves you files you cannot edit — and
on a distribution with SELinux enforcing the mounts are labelled `:z`, or
the tab would come up on a directory the container says is empty. Windows
means WSL2, because that is where tmux runs: with Docker Desktop's WSL
integration the paths are Linux paths and it is the Linux story exactly. A
project under `/mnt/c` works and is slow, as it is for everything else.

**podman, and the one way it is not docker.** podman runs rootless, which
means it has already put you inside a user namespace by the time a container
starts: there your own uid is the container's root and every number above it
is a subuid, so asking for `--user 501` the way docker is asked would run the
agent as a uid you have no account for and fill your project with files you
cannot edit, while not asking would hand the agent root — which Claude Code
will not skip permission prompts as. sticky adds
`--userns=keep-id:uid=…,gid=…`, which maps you to you, and the tab then runs
as your own uid with the project writable and owned by you. On Linux that
flag needs the subuid ranges `useradd` normally writes into `/etc/subuid`. A
machine without them — a managed box whose accounts come from a directory —
has one uid to give a container, yours, and there it is the container's root:
sticky notices, drops both flags and runs the agent as that root with
`IS_SANDBOX=1`, which is what Claude Code asks before it skips permission
prompts as root. What the agent writes is still yours outside, and
`sticky-chat sandbox` says so under podman when this is the case.
An image built before this needs its Dockerfile's last `chown` allowed to
fail — delete `~/.sticky/sandbox/Dockerfile` and it is rewritten. On
macOS podman needs its virtual machine up (`podman machine init`, `podman
machine start`) and shares `/Users`, `/private` and `/var/folders` with it,
which covers where projects live. A fence whose engine is not answering says
so at the prompt rather than taking the tab with it.

**The namespace fence (`bwrap`), on Linux, and untested.** `--sandbox bwrap`
draws the same fence without a container. [Bubblewrap][bwrap] makes a mount
namespace and the agent runs in it as an ordinary process of yours, seeing
the project at its own path, `~/.sticky/sandbox/<agent>` in place of your
home, `/usr` and `/etc` read-only, a `/tmp` of its own, and none of the rest
of your disk. No daemon, no image and nothing to build — and the compilers in
there are the ones you already have, which is the whole reason to want it: a
container image has to be taught Python, cargo and a JDK once per project,
and a namespace inherits them. `sticky-chat sandbox` says whether this
machine can run it, `sticky-chat refence --sandbox bwrap --pane <id>` moves a
running tab into it — and so does `C-g B`, once `bwrap` is the sandbox you
have chosen for new tabs — and everything else, notes, the sidebar, `resume`, the
conversation carried across, works exactly as it does for a container. The
two fences share the agent's home, so a tab moved from one to the other keeps
its login and its transcript without copying anything.

Two warnings, and they are the reason it says "untested" here and in the
code. Nobody has run it: it was written from bubblewrap's documentation on a
Mac, where bwrap cannot run at all, so what is checked is the command line it
composes and not the fence itself. Because of that it is never a default: you
answer `bwrap` at the prompt, or pass `--sandbox bwrap`, or say
`sticky-chat sandbox --set bwrap` once — and after that it is remembered like
any other answer. And it fences less than a container does:
`/usr` and `/etc` are the host's and readable, the
process is you with your uid, and anything bound writable — the project and
the agent's home — is writable. Also, an agent installed *under* your home,
which is where npm and Claude's own installer put it, is not inside a fence
that replaces your home; sticky checks before opening or moving a tab and
says so rather than leaving you a pane that died, and `--sandbox-arg` is how
you bind it in.

[bwrap]: https://github.com/containers/bubblewrap

What a container does not do: it is not a defence against someone who has
found a kernel bug, and it does not stop an agent sending what it can reach
out over the network. It is a fence against the thing that actually happens
— an agent that misreads an instruction and reads, rewrites or deletes the
wrong tree.

Two fences that need no sticky support, if you want them as well:
`--permission-mode`, `--allowedTools` / `--disallowedTools`, or
`permissions.allow` / `permissions.deny` in `~/.claude/settings.json`, which
takes patterns like `Read(./secrets/**)` and `Bash(rm:*)`; and `--agent-cmd`,
which takes a whole command line, so anything that ends by running the agent
goes in front of it: `env`, `nice`, a VM's `ssh`, a container runner of your
own.

## What survives what

| event | tmux session | the agent's conversation | your notes |
|---|---|---|---|
| closing the terminal window | survives — the tmux server is a daemon, so `sticky-chat` re-attaches | keeps running, mid-task included | kept |
| logging out or rebooting | gone; the server dies with the machine | `sticky-chat resume` brings back the set that was up | kept |
| `q` in the sidebar | window stays, `C-g r` reopens the pane | untouched | kept |

Notes are files, so they are the one thing that always survives.

## Where notes live

`~/.sticky/<project>-<hash>/<session-id>/notes.json` by default: one
directory per conversation, under the project it belongs to. That is what
makes a new tab start clean and a resumed tab find its notes again - the
agent's session id names the directory, so the same conversation always
comes back to the same notes.

Pass `--local` to keep them in `<project>/.sticky/<session-id>/notes.json`
instead; every command detects that directory on its own, so nothing else
needs a flag. A note taken outside a sticky tab (`sticky-chat add` from a
plain shell) joins whichever tab is open on that project; with two open it
asks which, and with none it lands in the project's own `notes.json` beside
those directories.

| variable | effect |
|---|---|
| `STICKY_HOME` | move the whole state directory (default `~/.sticky`) |
| `STICKY_LOCAL` | keep notes in the project, as `--local` does |
| `STICKY_SOCKET` | change the tmux socket name (default `sticky`) |
| `STICKY_VIRTUAL_ROWS` | give every tab a window this many rows tall |

## Settings

`~/.sticky/tmux.conf` is regenerated on every start and every reload, so
put your own tmux settings in `~/.sticky/user.conf`. It is sourced last, so
anything there wins:

```sh
# ~/.sticky/user.conf
set -g status-style "bg=colour236,fg=colour250"
set -g status-right "#[fg=cyan]C-g s#[default] send  #{session_name} "
set -g @sticky_continue off   # never send `continue` on a limit of its own accord
```

The status bar sets no colours of its own — it takes the terminal's
background and foreground and tells key names apart by weight — so it stays
readable in a light or a dark scheme.

## Troubleshooting

| symptom | cause |
|---|---|
| `sticky-chat: command not found` | the install directory is not on your `PATH` |
| `the command exited immediately` | the agent is not on your `PATH`; pass `--agent-cmd /full/path/to/claude` |
| no prompt after a drag, or `C-g c` says `returned 1` | tmux older than 3.7, which has no floating panes — check `tmux -V`, and see Requirements |
| a note turns orange | the text under it changed; the position shown is a guess |
| notes stuck off-screen | scroll back to the text, or `sticky-chat list` to see them all |
| `C-b` does nothing | inside sticky-chat the prefix is `C-g` |
| the sidebar is gone | `C-g r`, or `sticky-chat restore` |

`docs/DEV.md` covers the internals: how a note stays attached to its text, the
generated tmux config, the tall window, and how to run the tests.
