"""The shell-sock screen: the queue on the left, the selected job on the right.

Keys
  Tab / Shift+Tab  next / previous job that is waiting or running
  Up / Down        move through all jobs
  y                approve the selected job (after the screen jumped to it by itself,
                   only once it has been on screen for a moment)
  n                deny it
  r                deny it and type a reason, which Claude receives
  k                kill the selected running job
  v                switch between the readable command and the exact text sent
  c                copy the selected job's output to the clipboard
  q                quit (press twice when jobs are waiting or running)
The letter keys work in upper case too (Caps Lock on).
The queue scrolls to the bottom whenever a new request arrives.
"""

from __future__ import annotations

import subprocess
import sys
import time

from rich.console import Group
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Footer, Header, Input, OptionList, RichLog, Static
from textual.widgets.option_list import Option

import readable
from server import (
    APPROVAL_WAIT, CANCELLED, DENIED, DONE, ERROR, KEEP_LINES, KILLED, PENDING, RUNNING, TIMEOUT,
    Broker, Job, visible,
)

# When the screen moves the selection by itself (a request arrives with nothing
# selected, or the jump to the next waiting job after an answer), the job must
# be on screen this long before `y` works, so a double tap or a request that
# just arrived can't get approved unseen. A job you pick yourself, with a key
# or a click, can be approved at once: you chose to look at it.
GRACE = 1.0
LABEL_WIDTH = 20  # characters of a job's label shown in the queue

# Plain text symbols only: ⚠ ⏱ ▶ and friends turn into wide emoji in some fonts.
ICONS = {
    PENDING: ("?", "bold yellow"),
    RUNNING: ("▸", "bold cyan"),
    DONE: ("✓", "green"),
    DENIED: ("✗", "red"),
    TIMEOUT: ("◷", "red"),
    KILLED: ("■", "red"),
    CANCELLED: ("–", "dim"),
    ERROR: ("!", "red"),
}
LINT_STYLE = {"error": ("✗", "bold red"), "warning": ("!", "bold yellow"), "info": ("·", "cyan"), "style": ("·", "dim")}


def _span(seconds: float) -> str:
    s = max(int(seconds), 0)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def _secs(start: float | None, end: float | None = None) -> str:
    if start is None:
        return "0s"
    return _span((end or time.monotonic()) - start)


def _left(job: Job) -> str:
    """Time before a waiting request is given up on."""
    return _span(APPROVAL_WAIT - (time.monotonic() - job.created))


def status_text(job: Job) -> str:
    if job.state == PENDING:
        return f"waiting {_secs(job.created)}"
    if job.state == RUNNING:
        return f"running {_secs(job.started)}"
    if job.state == DONE:
        return f"exit {job.exit_code}"
    return job.state


def label(job: Job) -> str:
    """What the queue calls a job: its --name, else the Claude session's name, else the project."""
    return visible(job.name or job.session or job.project)


def list_prompt(job: Job) -> Text:
    icon, style = ICONS.get(job.state, ("?", ""))
    text = Text()
    text.append(f"{icon} ", style)
    name = label(job)
    name = name if len(name) <= LABEL_WIDTH else name[:LABEL_WIDTH - 1] + "…"
    text.append(f"{name:<{LABEL_WIDTH}} ")
    text.append(status_text(job), "dim" if job.state not in (PENDING, RUNNING) else style)
    return text


def status_line(job: Job) -> Text:
    t = Text()
    if job.state == PENDING:
        t.append(f" WAITING FOR YOU ({_secs(job.created)}) ", "bold black on yellow")
        t.append("  y approve · n deny · r deny with reason")
        t.append(f" · expires in {_left(job)}", "dim")
    elif job.state == RUNNING:
        t.append(f" RUNNING {_secs(job.started)} ", "bold black on cyan")
        t.append("  k kill")
    elif job.state == DONE:
        style = "bold black on green" if job.exit_code == 0 else "bold white on red"
        t.append(f" EXIT {job.exit_code} ", style)
        t.append(f"  after {_secs(job.started, job.ended)}")
    else:
        t.append(f" {job.state.upper()} ", "bold white on red" if job.state != CANCELLED else "reverse")
        if job.reason:
            t.append("  " + visible(job.reason))
    return t


def _grid(*widths: int | None) -> Table:
    """Label column + value column: long values wrap under themselves, not under the label."""
    grid = Table.grid(padding=(0, 1))
    for w in widths:
        if w is None:
            grid.add_column(ratio=1, overflow="fold")
        else:
            grid.add_column(width=w, no_wrap=True)
    return grid


def detail(job: Job, exact: bool = False) -> tuple[Group, str]:
    """Everything about a job: status, command, where, lint. Returns the
    renderable and a text key that changes whenever it should be redrawn.
    Built from Text pieces only, never markup, so a command can't inject styling."""
    key: list[str] = []

    status = status_line(job)
    key.append(status.plain)

    shown = job.cmd if exact else readable.pretty(job.cmd)
    body = Syntax("", "bash", theme="ansi_dark").highlight(visible(shown))
    body.rstrip()
    # highlight() returns no_wrap text, which the panel crops at its edge: a long
    # line would be approved half unseen. Wrap at spaces, fold anything longer.
    body.no_wrap = False
    body.overflow = "fold"
    command = _grid(1, None)
    command.add_row(Text("$", "bold"), body)
    if shown != job.cmd:
        command.add_row("", Text("line breaks added for reading · v shows the exact text", "dim italic"))
    elif exact and readable.pretty(job.cmd) != job.cmd:
        command.add_row("", Text("exactly as sent · v for the readable view", "dim italic"))
    key.append(shown)

    facts = _grid(7, None)
    if job.name:
        facts.add_row(Text("name:", "dim"), Text(visible(job.name), "bold"))
    facts.add_row(Text("wd:", "dim"), Text(visible(job.cwd or "(host home folder)")))
    facts.add_row(Text("from:", "dim"),
                  Text(f"{visible(job.project)} · container {visible(job.container)} · #{job.id} · "
                       f"run limit {_span(job.timeout)} once approved"))
    if job.session or job.session_id:
        session = Text(visible(job.session or "(no name yet)"), "bold" if job.session else "dim")
        if job.session_id:
            session.append(f" · {visible(job.session_id)}", "dim")
        facts.add_row(Text("claude:", "dim"), session)
    if job.stdin is not None:
        preview = job.stdin if len(job.stdin) <= 400 else job.stdin[:400] + " …"
        facts.add_row(Text("stdin:", "dim"), Text(f"{len(job.stdin.encode())} bytes\n{visible(preview)}"))

    if not job.lint_done:
        lint_value: Text | Table = Text("checking…", "dim")
    elif job.lint is None:
        lint_value = Text("ShellCheck not available", "dim")
    elif not job.lint:
        lint_value = Text("✓ no findings", "green")
    else:
        lint_value = _grid(1, None)
        for f in job.lint:
            icon, style = LINT_STYLE.get(f["level"], ("·", ""))
            line = Text(f["code"] + " ", style)
            if f["snippet"]:
                line.append(visible(f["snippet"]), "bold")
                line.append(" ")
            line.append(visible(f["message"]))
            lint_value.add_row(Text(icon, style), line)
    facts.add_row(Text("lint:", "dim"), lint_value)
    key.append(f"{job.cwd}|{job.lint_done}|{job.lint}")

    return Group(status, Text(""), command, Text(""), facts), "\n".join(key)


class ShellSockApp(App):
    TITLE = "shell-sock"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    #jobs { width: 42; height: 100%; border: round $primary; }
    #info-box { height: auto; max-height: 70%; border: round $primary; padding: 0 1; }
    #out { height: 1fr; border: round $primary; }
    #reason { display: none; }
    #reason.open { display: block; }
    """
    BINDINGS = [
        Binding("y,Y", "approve", "Approve"),
        Binding("n,N", "deny", "Deny"),
        Binding("r,R", "deny_reason", "Deny + reason"),
        Binding("k,K", "kill", "Kill"),
        Binding("v,V", "toggle_exact", "Exact text"),
        Binding("c,C", "copy_output", "Copy output"),
        Binding("tab", "cycle(1)", "Next active", priority=True),
        Binding("shift+tab", "cycle(-1)", "Prev active", show=False, priority=True),
        Binding("escape", "close_reason", show=False),
        Binding("q,Q", "quit_twice", "Quit"),
    ]

    def __init__(self, broker: Broker, address: str = "", shell: str = "", log: str = ""):
        super().__init__()
        self.broker = broker
        self.address, self.shell, self.log_path = address, shell, log
        self.selected_id: int | None = None
        self.shown_at = 0.0
        self.auto_pick: int | None = None  # a job the screen selected by itself, not you
        self.shown_lines = 0  # absolute count of output lines written for the selected job
        self.prompts: dict[int, str] = {}
        self.last_info = ""
        self.reason_for: int | None = None
        self.quit_armed = 0.0
        self.exact = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield OptionList(id="jobs")
            with Vertical():
                with VerticalScroll(id="info-box"):
                    yield Static(id="info")
                yield RichLog(id="out", wrap=True, min_width=20, max_lines=KEEP_LINES)
        yield Input(id="reason")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#jobs").border_title = "Queue"
        self.query_one("#info-box").border_title = "Command"
        self.query_one("#out").border_title = "Output"
        self.query_one("#info", Static).update(Text(
            f"Listening on {self.address}\nshell  {self.shell}\nlog    {self.log_path}\n\n"
            "Waiting for requests from containers.", "dim"))
        self.broker.on_new_pending = self._from_thread_new_pending
        self.set_interval(0.2, self.tick)
        self.query_one("#jobs").focus()

    # ---- live updates -------------------------------------------------------

    def _from_thread_new_pending(self, job: Job) -> None:
        if not self.is_running:
            return
        try:
            self.call_from_thread(self._announce, job)
        except Exception:
            pass  # app not running (starting up or shutting down)

    def _announce(self, job: Job) -> None:
        self.bell()
        who = visible(job.project) + (f" ({label(job)[:40]})" if job.name or job.session else "")
        self.notify(f"#{job.id} from {who} is waiting for you", timeout=4, markup=False)

    def tick(self) -> None:
        try:
            options = self.query_one("#jobs", OptionList)
        except NoMatches:
            return  # the screen is closing; the timer fired one last time
        jobs = self.broker.jobs()
        added = False
        for job in jobs:
            prompt = list_prompt(job)
            if job.id not in self.prompts:
                options.add_option(Option(prompt, id=str(job.id)))
                added = True
            elif self.prompts[job.id] != prompt.plain:
                options.replace_option_prompt(str(job.id), prompt)
            self.prompts[job.id] = prompt.plain
        for gone in set(self.prompts) - {j.id for j in jobs}:  # pruned by the broker
            options.remove_option(str(gone))
            del self.prompts[gone]
            if gone == self.selected_id:
                self.selected_id = None
        if options.highlighted is None and jobs:
            pending = [j for j in jobs if j.state == PENDING]
            self.select(pending[0] if pending else jobs[-1], auto=True)
        if added:  # keep the newest requests in view; the selection stays where it is
            options.scroll_end(animate=False)
        waiting = sum(j.state == PENDING for j in jobs)
        running = sum(j.state == RUNNING for j in jobs)
        self.sub_title = f"{waiting} waiting · {running} running · {self.address}"
        self.refresh_detail()

    def refresh_detail(self, full: bool = False) -> None:
        job = self.current()
        if job is None:
            return
        info, key = detail(job, self.exact)
        if full or key != self.last_info:
            self.query_one("#info", Static).update(info)
            self.last_info = key
        out = self.query_one("#out", RichLog)
        if full:
            out.clear()
            self.shown_lines = 0
        with job.lock:
            start = max(self.shown_lines - job.dropped, 0)
            new = job.lines[start:]
            self.shown_lines = job.dropped + len(job.lines)
        for stream, line in new:
            out.write(Text.from_ansi(line.rstrip("\r\n"), style="red" if stream == "err" else ""))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        job_id = int(event.option.id)
        if job_id != self.selected_id:
            self.selected_id = job_id
            # Only a selection the screen made itself has to sit for GRACE.
            self.shown_at = time.monotonic() if job_id == self.auto_pick else float("-inf")
            self.refresh_detail(full=True)
        self.auto_pick = None

    # ---- helpers ------------------------------------------------------------

    def current(self) -> Job | None:
        return self.broker.get(self.selected_id) if self.selected_id is not None else None

    def select(self, job: Job, auto: bool = False) -> None:
        """Highlight a job. `auto` when the screen picks it, not a key you pressed."""
        options = self.query_one("#jobs", OptionList)
        self.auto_pick = job.id if auto else None
        try:
            options.highlighted = options.get_option_index(str(job.id))
        except Exception:
            pass

    def next_pending(self) -> None:
        pending = self.broker.pending()
        if pending:
            self.select(pending[0], auto=True)

    # ---- actions ------------------------------------------------------------

    def action_approve(self) -> None:
        job = self.current()
        if not job or job.state != PENDING:
            return
        if time.monotonic() - self.shown_at < GRACE:
            self.notify(f"The screen just moved to #{job.id}. Check it, then press y again.",
                        severity="warning", timeout=2)
            return
        if self.broker.approve(job.id):
            self.next_pending()

    def action_deny(self) -> None:
        job = self.current()
        if job and job.state == PENDING and self.broker.deny(job.id):
            self.next_pending()

    def action_deny_reason(self) -> None:
        job = self.current()
        if not job or job.state != PENDING:
            return
        self.reason_for = job.id
        box = self.query_one("#reason", Input)
        box.placeholder = f"Why deny #{job.id}? Claude gets this text. Enter sends, Esc cancels."
        box.value = ""
        box.add_class("open")
        box.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.reason_for is not None:
            self.broker.deny(self.reason_for, event.value.strip())
        self.action_close_reason()
        self.next_pending()

    def action_close_reason(self) -> None:
        self.reason_for = None
        box = self.query_one("#reason", Input)
        box.remove_class("open")
        self.query_one("#jobs").focus()

    def action_kill(self) -> None:
        job = self.current()
        if job and self.broker.kill(job.id):
            self.notify(f"Killing #{job.id}", timeout=2)

    def action_toggle_exact(self) -> None:
        self.exact = not self.exact
        self.refresh_detail()

    def action_copy_output(self) -> None:
        job = self.current()
        if job is None:
            return
        with job.lock:
            lines, dropped = list(job.lines), job.dropped
        if not lines:
            self.notify(f"#{job.id} has no output to copy.", timeout=2)
            return
        text = "".join(Text.from_ansi(line.rstrip("\r\n")).plain + "\n" for _, line in lines)
        self.copy_text(text)
        note = f" (the first {dropped} lines are only in the log)" if dropped else ""
        self.notify(f"Copied {len(lines)} lines of #{job.id}'s output{note}.", timeout=3)

    def copy_text(self, text: str) -> None:
        """Put text on the clipboard: Windows' own clip.exe on the host, the terminal elsewhere."""
        if sys.platform == "win32":
            try:
                # clip.exe reads UTF-16 when the text starts with a byte order mark.
                subprocess.run(["clip"], input=b"\xff\xfe" + text.encode("utf-16-le"),
                               check=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
                return
            except (OSError, subprocess.SubprocessError):
                pass  # fall back to asking the terminal
        self.copy_to_clipboard(text)

    def action_cycle(self, step: int) -> None:
        if self.reason_for is not None:
            return
        active = [j for j in self.broker.jobs() if j.state in (PENDING, RUNNING)]
        if not active:
            return
        ids = [j.id for j in active]
        if self.selected_id in ids:
            target = active[(ids.index(self.selected_id) + step) % len(active)]
        else:
            later = [j for j in active if j.id > (self.selected_id or 0)]
            target = later[0] if step > 0 and later else active[0 if step > 0 else -1]
        self.select(target)

    def action_quit_twice(self) -> None:
        busy = [j for j in self.broker.jobs() if j.state in (PENDING, RUNNING)]
        if not busy or time.monotonic() - self.quit_armed < 2:
            self.exit()
            return
        self.quit_armed = time.monotonic()
        self.notify(f"{len(busy)} jobs waiting or running will be stopped. Press q again to quit.",
                    severity="warning", timeout=2)
