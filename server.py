#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["textual>=8,<9", "shellcheck-py>=0.10,<1"]
# ///
"""shell-sock server. Runs on the HOST, never in a container.

Containers send bash commands with `hostrun`. Each one waits in a queue until a
human approves it in the terminal app (tui.py). Approved commands run in Git
Bash, in parallel, and their output streams back to the container as it comes.

    uv run server.py              # listen on 127.0.0.1:7777
    uv run server.py --port 7778

This module is the engine and uses only the standard library; tui.py is the
screen. Keeping them apart lets the tests drive the engine without a terminal.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import queue
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import readable

DEFAULT_PORT = 7777
APPROVAL_WAIT = 3600  # seconds a request may wait for an answer
DEFAULT_TIMEOUT = 300  # run limit once approved, in seconds
MAX_TIMEOUT = 1800
KEEP_LINES = 20000  # output lines kept per job for the screen; Claude gets everything
KEEP_FINISHED = 100  # finished jobs kept on screen; the log keeps the rest
KEEP_LOG_DAYS = 30  # daily log files older than this are deleted
MAX_NAME = 40  # characters kept of a request's --name label

# Job states. PENDING -> APPROVED -> RUNNING -> one of the final ones.
PENDING, RUNNING = "pending", "running"
DONE, TIMEOUT, KILLED, DENIED, CANCELLED, ERROR = "done", "timeout", "killed", "denied", "cancelled", "error"
FINAL = {DONE, TIMEOUT, KILLED, DENIED, CANCELLED, ERROR}


def visible(text: str) -> str:
    """Make control and invisible characters visible.

    A command could carry terminal escapes, carriage returns or bidi overrides
    that hide part of it on screen. Everything except newline and tab is shown
    as an escape instead.
    """
    out = []
    for ch in text:
        if ch in "\n\t":
            out.append(ch)
        elif unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"):
            out.append(f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


class Job:
    _ids = itertools.count(1)

    def __init__(self, req: dict, sock: socket.socket | None = None):
        self.id = next(Job._ids)
        self.cmd: str = req["cmd"]
        self.cwd: str | None = req.get("cwd") or None
        self.stdin: str | None = req.get("stdin")
        self.timeout = max(1, min(int(req.get("timeout") or DEFAULT_TIMEOUT), MAX_TIMEOUT))
        self.project: str = str(req.get("project") or "?")
        self.container: str = str(req.get("container") or "?")
        # A short label from hostrun --name, saying what the request is for.
        # Whitespace is folded to single spaces, so it stays one line on screen.
        self.name: str = " ".join(str(req.get("name") or "").split())[:MAX_NAME]
        # The Claude session that asked, as hostrun reports it. A label only:
        # the container could claim anything here, as with project and container.
        self.session: str = str(req.get("session") or "")[:120]
        self.session_id: str = str(req.get("session_id") or "")[:64]
        self.sock = sock
        self.state = PENDING
        self.reason = ""
        self.exit_code: int | None = None
        self.created = time.monotonic()
        self.started: float | None = None
        self.ended: float | None = None
        self.lines: list[tuple[str, str]] = []  # (stream, text) for the screen
        self.dropped = 0  # lines dropped from the front of self.lines
        self.version = 0  # bumps on every change, so the screen knows what to redraw
        self.decided = threading.Event()
        self.kill_requested = False
        self.lint: list[dict] | None = None  # ShellCheck findings, filled in shortly after arrival
        self.lint_done = False
        self.lock = threading.Lock()

    def _bump(self) -> None:
        self.version += 1

    def decide(self, state: str, reason: str = "") -> bool:
        """Leave PENDING once. Returns False if it had already been decided."""
        with self.lock:
            if self.state != PENDING:
                return False
            self.state, self.reason = state, reason
            self._bump()
        self.decided.set()
        return True

    def set_state(self, state: str, reason: str = "", exit_code: int | None = None) -> None:
        with self.lock:
            self.state, self.reason, self.exit_code = state, reason, exit_code
            if state == RUNNING:
                self.started = time.monotonic()
            if state in FINAL:
                self.ended = time.monotonic()
            self._bump()

    def add_line(self, stream: str, text: str) -> None:
        with self.lock:
            self.lines.append((stream, text))
            if len(self.lines) > KEEP_LINES:
                extra = len(self.lines) - KEEP_LINES
                del self.lines[:extra]
                self.dropped += extra
            self._bump()

    def client_gone(self) -> bool:
        """True when hostrun has hung up (killed by a timeout, Esc in Claude, ...)."""
        if self.sock is None:
            return False
        try:
            readable, _, _ = select.select([self.sock], [], [], 0)
            if not readable:
                return False
            return self.sock.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True


class Broker:
    """Every job the server knows about, oldest first. Shared by HTTP threads and the screen."""

    def __init__(self) -> None:
        self._jobs: list[Job] = []
        self._lock = threading.Lock()
        self.on_new_pending = lambda job: None  # the screen sets this to ring a bell

    def add(self, job: Job) -> None:
        with self._lock:
            self._jobs.append(job)
        threading.Thread(target=self._lint, args=(job,), daemon=True).start()
        self.on_new_pending(job)
        self.prune()

    @staticmethod
    def _lint(job: Job) -> None:
        found = readable.lint(job.cmd)
        with job.lock:
            job.lint, job.lint_done = found, True
            job._bump()

    def prune(self, keep: int = KEEP_FINISHED) -> None:
        """Forget all but the newest `keep` finished jobs. Waiting and running ones stay."""
        with self._lock:
            finished = [j for j in self._jobs if j.state in FINAL]
            drop = {j.id for j in finished[:-keep]} if len(finished) > keep else set()
            if drop:
                self._jobs = [j for j in self._jobs if j.id not in drop]

    def jobs(self) -> list[Job]:
        with self._lock:
            return list(self._jobs)

    def pending(self) -> list[Job]:
        return [j for j in self.jobs() if j.state == PENDING]

    def get(self, job_id: int) -> Job | None:
        return next((j for j in self.jobs() if j.id == job_id), None)

    def approve(self, job_id: int) -> bool:
        job = self.get(job_id)
        return bool(job) and job.decide(RUNNING)

    def deny(self, job_id: int, reason: str = "") -> bool:
        job = self.get(job_id)
        return bool(job) and job.decide(DENIED, reason or "denied by user")

    def kill(self, job_id: int) -> bool:
        job = self.get(job_id)
        if not job or job.state != RUNNING:
            return False
        job.kill_requested = True
        return True

    def kill_all(self) -> None:
        for job in self.jobs():
            if job.state == PENDING:
                job.decide(CANCELLED, "the host server stopped")
            elif job.state == RUNNING:
                job.kill_requested = True


def find_shell() -> str:
    explicit = os.environ.get("SHELL_SOCK_BASH")
    if explicit:
        return explicit
    if os.name == "nt":
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        if git_bash.exists():
            return str(git_bash)
        found = shutil.which("bash")
        # C:\Windows\System32\bash.exe is WSL, not Git Bash.
        if found and "system32" not in found.lower():
            return found
        sys.exit("Git Bash not found. Set SHELL_SOCK_BASH to the full path of bash.exe.")
    return shutil.which("bash") or "/bin/sh"


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, 9)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run(job: Job, shell: str, emit) -> None:
    """Run an approved job. `emit(event)` streams each event to hostrun."""
    cwd = job.cwd or str(Path.home())
    if not os.path.isdir(cwd):
        job.set_state(ERROR, f"folder does not exist on the host: {cwd}")
        return
    extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(
            [shell, "-c", job.cmd],
            cwd=cwd,
            stdin=subprocess.PIPE if job.stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **extra,
        )
    except OSError as exc:
        job.set_state(ERROR, f"could not start {shell}: {exc}")
        return
    job.set_state(RUNNING)
    try:
        emit({"state": RUNNING})  # tells hostrun the wait is over; an old hostrun ignores it
    except OSError:
        pass  # the loop below notices the client is gone
    events: "queue.Queue[tuple[str, str] | None]" = queue.Queue()

    def pump(pipe, name: str) -> None:
        for raw in iter(pipe.readline, b""):
            text = raw.decode("utf-8", "replace")
            job.add_line(name, text)
            events.put((name, text))
        pipe.close()
        events.put(None)

    def feed() -> None:
        try:
            proc.stdin.write(job.stdin.encode())
            proc.stdin.close()
        except OSError:
            pass

    threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True).start()
    threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True).start()
    if job.stdin is not None:
        threading.Thread(target=feed, daemon=True).start()

    open_streams, outcome, client_ok = 2, None, True
    while open_streams:
        try:
            item = events.get(timeout=0.25)
        except queue.Empty:
            item = ()
        if item is None:
            open_streams -= 1
        elif item and client_ok:
            try:
                emit({item[0]: item[1]})
            except OSError:
                client_ok = False
        if outcome is None:
            if time.monotonic() - job.started > job.timeout:
                outcome = (TIMEOUT, f"timed out after {job.timeout}s")
            elif job.kill_requested:
                outcome = (KILLED, "stopped by the user on the host")
            elif not client_ok or job.client_gone():
                outcome = (CANCELLED, "stopped from the container (hostrun ended)")
            if outcome:
                kill_tree(proc)
    code = proc.wait()
    if outcome:
        job.set_state(outcome[0], outcome[1], code)
    else:
        job.set_state(DONE, "", code)


class Handler(BaseHTTPRequestHandler):
    server: "ShellSockServer"

    def log_message(self, *args) -> None:  # silence the default access log
        pass

    def emit(self, event: dict) -> None:
        self.wfile.write((json.dumps(event) + "\n").encode())
        self.wfile.flush()

    def do_POST(self) -> None:
        if self.path != "/run":
            self.send_error(404)
            return
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if not isinstance(req.get("cmd"), str) or not req["cmd"].strip():
                raise ValueError("cmd must be a non-empty string")
            if req.get("stdin") is not None and not isinstance(req["stdin"], str):
                raise ValueError("stdin must be a string")
            job = Job(req, self.connection)
        except (ValueError, TypeError, KeyError) as exc:
            self.send_response(400)
            self.end_headers()
            self.emit({"status": ERROR, "reason": f"bad request: {exc}"})
            return

        # The reply is a stream of JSON lines: output as it arrives, then a final status.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        self.server.broker.add(job)
        deadline = time.monotonic() + APPROVAL_WAIT
        while not job.decided.wait(0.5):
            if job.client_gone():
                job.decide(CANCELLED, "the container stopped waiting")
            elif time.monotonic() > deadline:
                job.decide(CANCELLED, f"no answer within {APPROVAL_WAIT // 60} minutes")
        if job.state == RUNNING:
            run(job, self.server.shell, self.emit)
        self.server.audit(job)
        self.server.broker.prune()
        try:
            self.emit({"status": job.state, "reason": job.reason, "exit_code": job.exit_code})
        except OSError:
            pass


class ShellSockServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, shell: str, log_dir: Path | None):
        super().__init__(addr, Handler)
        self.broker = Broker()
        self.shell = shell
        self.log_dir = log_dir
        self._log_lock = threading.Lock()
        self._pruned_on: date | None = None

    def prune_logs(self, today: date) -> None:
        """Delete daily log files older than KEEP_LOG_DAYS. Runs once a day."""
        if self._pruned_on == today or self.log_dir is None:
            return
        self._pruned_on = today
        cutoff = (today - timedelta(days=KEEP_LOG_DAYS)).isoformat()
        for f in self.log_dir.glob("shell-sock-*.log"):
            if f.stem.removeprefix("shell-sock-") < cutoff:
                f.unlink(missing_ok=True)

    def audit(self, job: Job) -> None:
        """One JSON line per request in <log_dir>/shell-sock-YYYY-MM-DD.log."""
        if self.log_dir is None:
            return
        with job.lock:
            entry = {
                "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "id": job.id,
                "name": job.name,
                "project": job.project,
                "container": job.container,
                "session": job.session,
                "session_id": job.session_id,
                "cwd": job.cwd,
                "cmd": job.cmd,
                "status": job.state,
                "reason": job.reason,
                "exit_code": job.exit_code,
                "stdout": "".join(t for s, t in job.lines if s == "out"),
                "stderr": "".join(t for s, t in job.lines if s == "err"),
            }
        today = date.today()
        with self._log_lock:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self.prune_logs(today)
            with open(self.log_dir / f"shell-sock-{today.isoformat()}.log", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")


def serve(host: str, port: int, shell: str, log_dir: Path | None) -> ShellSockServer:
    srv = ShellSockServer((host, port), shell, log_dir)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main() -> None:
    p = argparse.ArgumentParser(description="Approve and run bash commands sent from containers.")
    p.add_argument("--port", type=int, default=int(os.environ.get("SHELL_SOCK_PORT", DEFAULT_PORT)))
    p.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    p.add_argument("--log-dir", default=str(Path.home() / ".shell-sock"),
                   help=f"folder for daily audit logs, kept {KEEP_LOG_DAYS} days (default ~/.shell-sock)")
    args = p.parse_args()

    if os.name == "nt" and not sys.stdin.isatty():
        sys.exit("This window can't run the shell-sock screen (plain Git Bash/mintty).\n"
                 "Start it from Windows Terminal or the VS Code terminal instead.")
    shell = find_shell()
    srv = serve(args.host, args.port, shell, Path(args.log_dir))

    from tui import ShellSockApp

    ShellSockApp(srv.broker, f"{args.host}:{args.port}", shell, args.log_dir).run()
    srv.broker.kill_all()
    time.sleep(0.5)  # let request threads kill their processes and reply
    srv.shutdown()


if __name__ == "__main__":
    main()
