#!/usr/bin/env python3
"""FlowScope Phase 1 - Single-File Raw Terminal Recorder."""

import codecs
import errno
import fcntl
import json
import os
import pty
import select
import signal
import struct
import sys
import termios
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
import typer

app = typer.Typer(
    name="flowscope",
    help="FlowScope - Terminal Session Recorder",
    add_completion=False,
)
console = Console()

READ_CHUNK = 4096


# --- Models ---
@dataclass
class Event:
    time: str
    type: str  # "output" | "input"
    text: str


@dataclass
class Session:
    session_id: str
    started_at: str
    shell: str
    ended_at: str = ""
    duration: float = 0.0
    events: list[Event] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "started_at": self.started_at,
            "shell": self.shell,
            "events": [asdict(e) for e in self.events],
            "ended_at": self.ended_at,
            "duration": self.duration,
        }


def _get_size() -> tuple[int, int]:
    """Return (rows, cols) of the real controlling terminal."""
    try:
        size = os.get_terminal_size()  # (columns, lines)
        return size.lines, size.columns
    except OSError:
        return 24, 80


def _set_pty_size(fd: int, rows: int, cols: int) -> None:
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


# --- Recorder Engine ---
def record_session(sessions_dir: Path = Path("sessions")) -> Path:
    sessions_dir.mkdir(parents=True, exist_ok=True)

    session_id = str(uuid.uuid4())
    started_dt = datetime.now(timezone.utc)
    timestamp_str = started_dt.strftime("%Y%m%d_%H%M%S")
    # session_id fragment avoids collisions between sessions started in
    # the same second.
    session_path = sessions_dir / f"{timestamp_str}_{session_id[:8]}.json"
    shell = os.environ.get("SHELL", "/bin/bash")

    session = Session(
        session_id=session_id,
        started_at=started_dt.isoformat(),
        shell=shell,
    )

    is_tty = sys.stdin.isatty()
    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    old_settings = termios.tcgetattr(stdin_fd) if is_tty else None

    # Real pty: a genuine kernel terminal device (master/slave pair), not
    # a simulated one. The child shell attaches to the slave end exactly
    # as it would to any terminal; we only ever touch the master end.
    pid, master_fd = pty.fork()

    if pid == 0:
        # Child: now running with the pty slave as its controlling
        # terminal (pty.fork() handles the setsid/TIOCSCTTY dance).
        os.execvp(shell, [shell])
        os._exit(1)  # exec failed

    # --- Parent: pure byte relay, nothing else ---
    rows, cols = _get_size()
    _set_pty_size(master_fd, rows, cols)

    # Incremental decoders so a multi-byte UTF-8 character split across
    # two reads doesn't get corrupted into a stray replacement char.
    out_decoder = codecs.getincrementaldecoder("utf-8")("replace")
    in_decoder = codecs.getincrementaldecoder("utf-8")("replace")

    start_time = time.time()
    resized = False

    def handle_winch(signum, frame):
        nonlocal resized
        resized = True

    old_winch = None
    try:
        if is_tty:
            # Raw mode exactly once, restored exactly once. No manual
            # OPOST/ONLCR patching, no cbreak: we let bytes pass straight
            # through in both directions, the same way `script` does, and
            # let the child pty's own line discipline handle echo/redraw.
            tty_mode_backup = termios.tcgetattr(stdin_fd)
            new_mode = termios.tcgetattr(stdin_fd)
            # equivalent to tty.setraw but inline so it's obvious this is
            # the only termios change we make
            new_mode[0] &= ~(termios.BRKINT | termios.ICRNL | termios.INPCK
                              | termios.ISTRIP | termios.IXON)
            new_mode[1] &= ~termios.OPOST
            new_mode[2] &= ~(termios.CSIZE | termios.PARENB)
            new_mode[2] |= termios.CS8
            new_mode[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
            new_mode[6][termios.VMIN] = 1
            new_mode[6][termios.VTIME] = 0
            termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, new_mode)
            old_settings = tty_mode_backup

            old_winch = signal.signal(signal.SIGWINCH, handle_winch)

        while True:
            if resized:
                rows, cols = _get_size()
                _set_pty_size(master_fd, rows, cols)
                resized = False

            try:
                rlist, _, _ = select.select([stdin_fd, master_fd], [], [], 0.5)
            except InterruptedError:
                continue  # e.g. SIGWINCH landed mid-select

            if master_fd in rlist:
                try:
                    data = os.read(master_fd, READ_CHUNK)
                except OSError as e:
                    if e.errno == errno.EIO:
                        break  # child exited, slave side closed
                    raise
                if not data:
                    break
                os.write(stdout_fd, data)
                text = out_decoder.decode(data)
                if text:
                    session.events.append(
                        Event(datetime.now(timezone.utc).isoformat(), "output", text)
                    )

            if stdin_fd in rlist:
                data = os.read(stdin_fd, READ_CHUNK)
                if not data:
                    continue  # stdin EOF (e.g. piped input); pty stays open
                os.write(master_fd, data)
                text = in_decoder.decode(data)
                if text:
                    session.events.append(
                        Event(datetime.now(timezone.utc).isoformat(), "input", text)
                    )

            # Exit once the child has actually terminated and there's
            # nothing left buffered to drain.
            wpid, _ = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                # Drain any remaining buffered output before stopping.
                try:
                    while True:
                        r, _, _ = select.select([master_fd], [], [], 0)
                        if master_fd not in r:
                            break
                        data = os.read(master_fd, READ_CHUNK)
                        if not data:
                            break
                        os.write(stdout_fd, data)
                        text = out_decoder.decode(data)
                        if text:
                            session.events.append(
                                Event(datetime.now(timezone.utc).isoformat(), "output", text)
                            )
                except OSError:
                    pass
                break
    finally:
        if is_tty:
            if old_settings:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_settings)
            if old_winch is not None:
                signal.signal(signal.SIGWINCH, old_winch)

        try:
            os.close(master_fd)
        except OSError:
            pass

        session.ended_at = datetime.now(timezone.utc).isoformat()
        session.duration = round(time.time() - start_time, 2)

        with open(session_path, "w", encoding="utf-8") as f:
            json.dump(session.to_dict(), f, indent=2)

    return session_path


# --- CLI Commands ---
@app.callback()
def main():
    """FlowScope - Terminal Session Recorder"""
    pass


@app.command()
def record():
    """Start an interactive terminal recording session."""
    console.print("\n[bold cyan]FlowScope Recorder[/bold cyan]")
    console.print("Recording...\n")
    console.print("Type 'exit' when finished.\n")

    saved_path = record_session()

    console.print(f"\n[bold green]Session saved:[/bold green]\n  {saved_path}\n")


if __name__ == "__main__":
    app()