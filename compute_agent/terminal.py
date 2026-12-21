"""
Terminal sessions for workspace containers (PTY around `docker exec`).

TerminalSession: pty.openpty() + TIOCSWINSZ (default 160×40) →
`docker exec -i -t … sh` in the container. The docker CLI detects the
PTY and creates the container TTY at the client TTY size. Resizes
are only forwarded by the CLI on SIGWINCH — it never gets that signal
on its own (no controlling TTY, start_new_session) → resize() does
TIOCSWINSZ and then manually fires SIGWINCH at the CLI.

The master fd is nonblocking and attached to loop.add_reader: output
→ on_output(bytes) (binary WS frames). EIO on the master = shell exited
→ on_exit(code). Input/resize run in the executor (os.write/ioctl).

Construction MUST happen in the event loop thread (add_reader).

Orphan protection: if the docker-exec client dies, the shell tree survives
INSIDE the container (known Docker behavior). The shell therefore writes
its PID to a PID file in the container tmpfs; close() kills the
process tree in the container via /proc walk before the CLI is stopped
(same pattern as runs.py).
"""

import asyncio
import fcntl
import os
import pty
import signal
import struct
import subprocess
import termios
import uuid

from . import docker_ops


class TerminalSession:
    def __init__(self, key: str, loop: asyncio.AbstractEventLoop,
                 on_output, on_exit,
                 script_path: str | None = None) -> None:
        """on_output(data: bytes) / on_exit(code: int | None) — sync
        callbacks; may create tasks but don't block.

        script_path: PTY starts the script directly as the main process
        (instead of an interactive shell) — for the play buttons in the
        file tree. End → PTY closes → on_exit."""
        self._key = key
        self._sid = uuid.uuid4().hex[:12]
        self._loop = loop
        self._closed = False
        self._on_output = on_output
        self._on_exit = on_exit

        master, slave = pty.openpty()
        self._master = master
        fcntl.ioctl(master, termios.TIOCSWINSZ,
                    struct.pack("HHHH", 40, 160, 0, 0))
        # PID file: $$ is the exec'd sh; "exec <shell>" keeps the PID,
        # afterwards it belongs to the interactive shell (so close can kill the
        # whole tree).
        # Full session: bash if present in the image —
        # interactive bash provides tab completion (readline), expands
        # \u/\h/\w in the prompt and reads ~/.bashrc (HOME from the image).
        # PS1 is set in the wrapper because the shell type is only
        # known there: dash (fallback) does NOT expand \w escape sequences
        # (would be displayed literally) → static prompt there.
        # ${CONDA_DEFAULT_ENV:+…} shows an active conda
        # env in the prompt (re-evaluated by bash on every prompt).
        pidfile = f"/tmp/.aicampus_term_{self._sid}.pid"
        if script_path:
            # Single-quote escape protects against ' in the path. exec keeps
            # the sh PID → orphan kill (comm check) covers bash.
            esc = script_path.replace("'", "'\\''")
            shell_cmd = f"echo $$ > {pidfile}; exec bash '{esc}'"
        else:
            shell_cmd = (
                f"echo $$ > {pidfile}; "
                "if command -v bash >/dev/null 2>&1; then "
                r"PS1='\u@\h:\w${CONDA_DEFAULT_ENV:+($CONDA_DEFAULT_ENV)}\$ '; "
                "export PS1; exec bash; "
                r"else PS1='$ '; export PS1; exec sh; fi"
            )
        self._proc = subprocess.Popen(
            ["docker", "exec", "-i", "-t",
             "-e", "TERM=xterm-256color",
             "-w", "/workspace",
             docker_ops.container_name(key), "sh", "-c", shell_cmd],
            stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True)
        os.close(slave)
        flags = fcntl.fcntl(master, fcntl.F_GETFL)
        fcntl.fcntl(master, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        loop.add_reader(master, self._on_readable)

    # ── add_reader callback (event loop thread) ───────────────────

    def _on_readable(self) -> None:
        try:
            data = os.read(self._master, 65536)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""
        if not data:  # EIO: child process (docker exec) ended
            self.close()
            return
        try:
            self._on_output(data)
        except Exception:
            pass

    # ── Public API (async, executor-based) ──────────────────────

    async def write_input(self, data: bytes) -> None:
        if self._closed or not data:
            return
        try:
            await self._loop.run_in_executor(
                None, os.write, self._master, data)
        except OSError:
            pass

    async def resize(self, cols: int, rows: int) -> None:
        if self._closed:
            return
        cols = max(2, min(int(cols), 500))
        rows = max(1, min(int(rows), 200))

        def _apply() -> None:
            fcntl.ioctl(self._master, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0))
            # The CLI has NO controlling TTY (start_new_session) → the
            # kernel never delivers SIGWINCH. We fire it manually AFTER
            # TIOCSWINSZ: the CLI handler then reads the new size from
            # its stdin (client TTY) and forwards it to the daemon
            # (exec-resize). Without this step the container TTY stays
            # at the attach-time size → bash/readline computes with a different
            # width than xterm renders → wrap/cursor desync.
            if self._proc.poll() is None:
                try:
                    os.kill(self._proc.pid, signal.SIGWINCH)
                except (ProcessLookupError, PermissionError, OSError):
                    pass

        try:
            await self._loop.run_in_executor(None, _apply)
        except (OSError, ValueError):
            pass

    def _kill_tree_in_container(self) -> None:
        """Kill the session's shell process tree in the container (best effort).

        The command reads the PID, removes the file IMMEDIATELY and additionally
        checks /proc/<pid>/comm — a reused PID (shell
        exited normally + PID recycling before close came) no longer
        hits a foreign process.
        """
        from .runs import _TREE_KILL
        pf = f"/tmp/.aicampus_term_{self._sid}.pid"
        cmd = (
            f"{_TREE_KILL}; pid=$(cat {pf} 2>/dev/null); rm -f {pf}; "
            "[ -n \"$pid\" ] && [ -d /proc/$pid ] && "
            'case $(tr -d "[:space:]" < /proc/$pid/comm 2>/dev/null) in '
            'sh|dash|bash|ash) kt "$pid";; esac'
        )
        try:
            docker_ops._docker("exec", docker_ops.container_name(self._key),
                               "sh", "-c", cmd, timeout=30, check=False)
        except Exception:
            pass  # container gone / daemon problem → CLI kill still works

    def close(self) -> None:
        """Idempotent: unregister reader, kill shell tree in the container,
        close PTY, kill CLI process, fire on_exit (with exit code,
        if known)."""
        if self._closed:
            return
        self._closed = True
        try:
            self._loop.remove_reader(self._master)
        except Exception:
            pass
        # kill the shell tree INSIDE the container first (executor, non-blocking),
        # then the CLI — the other way round would orphan the tree.
        try:
            self._loop.run_in_executor(None, self._kill_tree_in_container)
        except RuntimeError:
            pass  # loop already ended → CLI kill only
        try:
            os.close(self._master)
        except OSError:
            pass
        if self._proc.poll() is None:
            try:
                os.killpg(self._proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    self._proc.kill()
                except Exception:
                    pass
        code = self._proc.returncode
        if code is None:
            try:
                code = self._proc.wait(timeout=3)
            except Exception:
                code = None
        try:
            self._on_exit(code)
        except Exception:
            pass
