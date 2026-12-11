"""Putting a selection on the system clipboard."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys


def clipboard_command() -> list[str] | None:
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        return ["pbcopy"]
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        return ["wl-copy"]
    if shutil.which("xclip"):
        return ["xclip", "-selection", "clipboard"]
    if shutil.which("xsel"):
        return ["xsel", "--clipboard", "--input"]
    return None


def to_clipboard(text: str, socket: str = "", client: str = "") -> bool:
    """Put the selection on the system clipboard as well as tmux's buffer.

    A drag that opens the note prompt should still have copied, so this runs
    before anything else can go wrong and never raises.

    Over ssh the clipboard that matters is the one on the machine you are
    typing at, and xclip here either has no display or writes to the wrong
    one. tmux can reach it: `load-buffer -w` hands the text to the terminal
    of the client as an OSC 52 sequence. So that is used whenever the local
    command is missing or fails, and over ssh as well as it.
    """
    copied = False
    command = clipboard_command()
    if command:
        try:
            subprocess.run(command, input=text, text=True, check=True,
                           timeout=5, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            copied = True
        except (OSError, subprocess.SubprocessError):
            pass
    if socket and (not copied or os.environ.get("SSH_CONNECTION")):
        flag = "-S" if "/" in socket else "-L"
        target = ["-t", client] if client else []
        try:
            subprocess.run(["tmux", flag, socket, "load-buffer", "-w",
                            *target, "-"], input=text, text=True, check=True,
                           timeout=5, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            copied = True
        except (OSError, subprocess.SubprocessError):
            pass
    return copied
