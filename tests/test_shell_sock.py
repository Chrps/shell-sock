"""Tests for shell-sock. Run from the project root:

    uv run --no-project --with 'textual>=8,<9' python -m unittest discover -s tests -v

Without Textual installed, the screen tests are skipped and the rest still run.
"""

import asyncio
import importlib.machinery
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import readable  # noqa: E402
import server  # noqa: E402

_loader = importlib.machinery.SourceFileLoader("hostrun", str(ROOT / "hostrun"))
_spec = importlib.util.spec_from_loader("hostrun", _loader)
hostrun = importlib.util.module_from_spec(_spec)
_loader.exec_module(hostrun)

try:
    import tui  # noqa: E402
except ImportError:
    tui = None

MOUNTINFO = "\n".join([
    r"1404 1389 0:68 /Users/me/code/proj-a /workspace/proj-a rw,noatime - 9p C:\134 rw,aname=drvfs;path=C:\;uid=0",
    r"1405 1389 0:68 /Users/me/My\040Code/proj-b /workspace/proj-b rw,noatime - 9p D:\134 rw,aname=drvfs;path=D:\;uid=0",
    r"718 1405 0:68 /Users/me/code/.devcontainer/env.shadow /workspace/proj-a/.env ro - 9p C:\134 rw,aname=drvfs",
    r"719 1405 8:64 /data/docker/volumes/x/_data /workspace/proj-a/.venv rw - ext4 /dev/sde rw",
    r"1433 1389 8:64 / /home/dev rw - ext4 /dev/sde rw",
])


class MountMapping(unittest.TestCase):
    def setUp(self):
        self.mounts = hostrun.host_mounts(MOUNTINFO)

    def test_only_windows_drive_mounts(self):
        self.assertEqual(self.mounts, [
            ("/workspace/proj-a", "C:/Users/me/code/proj-a"),
            ("/workspace/proj-b", "D:/Users/me/My Code/proj-b"),
            ("/workspace/proj-a/.env", "C:/Users/me/code/.devcontainer/env.shadow"),
        ])

    def test_subfolder(self):
        self.assertEqual(hostrun.to_host("/workspace/proj-a/src/x", self.mounts),
                         ("C:/Users/me/code/proj-a/src/x", "proj-a"))

    def test_mount_root_and_spaces(self):
        self.assertEqual(hostrun.to_host("/workspace/proj-b/", self.mounts),
                         ("D:/Users/me/My Code/proj-b", "proj-b"))

    def test_prefix_is_not_a_match(self):
        self.assertIsNone(hostrun.to_host("/workspace/proj-ab", self.mounts))
        self.assertIsNone(hostrun.to_host("/tmp", self.mounts))


class Visible(unittest.TestCase):
    def test_hides_nothing(self):
        self.assertEqual(server.visible("ls\x1b[2K\rrm -rf ~"), "ls\\x1b[2K\\x0drm -rf ~")
        self.assertEqual(server.visible("echo \u202eabc"), "echo \\u202eabc")
        self.assertEqual(server.visible("a\n\tb"), "a\n\tb")


class Pretty(unittest.TestCase):
    """Line breaks may only be added where bash reads them the same way."""

    SAMPLES = [
        "cd /tmp && echo one && echo two || echo never; echo 'a && b; c | d' | tr a-z A-Z",
        'x="$(echo "inner && still inner" | wc -w)" && echo "$x words"; echo ${HOME:+home is set} && true',
        "for i in 1 2 3; do echo $i; done | sort -r && echo `echo back && echo ticks` # trailing && comment",
        "[[ -d /tmp && -n x ]] && echo test-ok; (cd /tmp && pwd) && echo $((1 + 2)) && echo done-subshell-ok",
        "echo 'unterminated && quote; echo should-be-left-alone-because-the-scanner-gives-up",
        "cat <<EOF && echo here-doc-left-alone-because-the-scanner-gives-up-on-it\nhi && there\nEOF",
        "echo redirect-test >| /dev/null && echo 2>&1 stderr-merge-test && echo x |& cat && echo end-of-it",
        "printf 'b\\na\\nc\\n' | sort | tr a-z A-Z | head -2 | cat | cat | cat | cat | cat | cat | cat | cat",
        'cd "$(git rev-parse --show-toplevel 2>/dev/null || echo /tmp)" && echo $USER is on && ls | wc -l; echo "done"',
    ]

    def bash(self, cmd):
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, cwd="/tmp")

    def test_same_output_as_original(self):
        for cmd in self.SAMPLES:
            cmd = cmd.replace("\\n", "\n")
            shown = readable.pretty(cmd)
            with self.subTest(cmd=cmd):
                if "'unterminated" in cmd or "<<EOF" in cmd:
                    self.assertEqual(shown, cmd)
                    continue
                self.assertIn("\n", shown)
                a, b = self.bash(cmd), self.bash(shown)
                self.assertEqual((a.stdout, a.stderr, a.returncode), (b.stdout, b.stderr, b.returncode))

    def test_only_breaks_are_added(self):
        for cmd in self.SAMPLES:
            shown = readable.pretty(cmd)
            self.assertEqual("".join(shown.split()), "".join(cmd.split()))

    def test_short_commands_untouched(self):
        self.assertEqual(readable.pretty("cd x && ls"), "cd x && ls")

    def test_breaks_at_top_level_operators_but_keeps_short_pipes(self):
        cmd = "cd /some/long/folder/name && npm ci && npm run build | tee build.log; echo finished"
        self.assertEqual(readable.pretty(cmd),
                         "cd /some/long/folder/name &&\n  npm ci &&\n  npm run build | tee build.log;\necho finished")

    def test_breaks_a_long_pipeline(self):
        cmd = "cat /var/log/some-very-long-file-name.log | grep -v debug-noise | sort | uniq -c | sort -rn"
        self.assertEqual(readable.pretty(cmd),
                         "cat /var/log/some-very-long-file-name.log |\n  grep -v debug-noise |\n  sort |\n"
                         "  uniq -c |\n  sort -rn")


@unittest.skipIf(readable.SHELLCHECK is None, "ShellCheck not installed")
class Lint(unittest.TestCase):
    def test_finds_unquoted_variable(self):
        found = readable.lint("rm -rf $dir/*")
        self.assertTrue(any(f["code"] == "SC2086" and f["snippet"] == "$dir" for f in found))

    def test_clean_command(self):
        self.assertEqual(readable.lint('echo "hi"'), [])


class Housekeeping(unittest.TestCase):
    def test_keeps_newest_finished_jobs_and_all_active(self):
        broker = server.Broker()
        jobs = [server.Job({"cmd": f"echo {i}"}) for i in range(8)]
        for job in jobs:
            broker.add(job)
        for job in jobs[:6]:
            job.decide(server.DENIED, "x")
        broker.prune(keep=2)
        self.assertEqual([j.id for j in broker.jobs()], [j.id for j in jobs[4:]])

    def test_daily_logs_older_than_30_days_are_deleted(self):
        from datetime import date
        folder = Path(tempfile.mkdtemp())
        for day in ("2026-09-01", "2026-10-04", "2026-10-05", "2026-11-03"):
            (folder / f"shell-sock-{day}.log").write_text("{}\n")
        srv = server.ShellSockServer(("127.0.0.1", 0), "bash", folder)
        try:
            srv.prune_logs(date(2026, 11, 3))
        finally:
            srv.server_close()
        self.assertEqual(sorted(f.name for f in folder.iterdir()),
                         ["shell-sock-2026-10-04.log", "shell-sock-2026-10-05.log", "shell-sock-2026-11-03.log"])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


SID = "0123abcd-0000-4000-8000-000000000000"


def fake_claude_config(*entries: dict) -> str:
    """A Claude config folder holding one transcript for session SID."""
    config = Path(tempfile.mkdtemp())
    (config / "projects" / "-workspace-demo").mkdir(parents=True)
    lines = [json.dumps({"type": "user", "message": "mentions \"ai-title\" in passing"})]
    lines += [json.dumps({**e, "sessionId": SID}) for e in entries]
    (config / "projects" / "-workspace-demo" / f"{SID}.jsonl").write_text("\n".join(lines) + "\n")
    return str(config)


class ClaudeSession(unittest.TestCase):
    def session(self, config, sid=SID):
        env = {"CLAUDE_CONFIG_DIR": config, "CLAUDE_CODE_SESSION_ID": sid}
        with unittest.mock.patch.dict(os.environ, env):
            return hostrun.claude_session()

    def test_rename_wins_over_auto_title_and_last_counts(self):
        config = fake_claude_config({"type": "ai-title", "aiTitle": "Old"},
                                    {"type": "custom-title", "customTitle": "My rename"},
                                    {"type": "ai-title", "aiTitle": "Newer auto"})
        self.assertEqual(self.session(config), ("My rename", "0123abcd"))

    def test_auto_title(self):
        config = fake_claude_config({"type": "ai-title", "aiTitle": "A"}, {"type": "ai-title", "aiTitle": "B"})
        self.assertEqual(self.session(config), ("B", "0123abcd"))

    def test_no_transcript_or_no_session(self):
        self.assertEqual(self.session(tempfile.mkdtemp()), (None, "0123abcd"))
        self.assertEqual(self.session(tempfile.mkdtemp(), sid="../../etc/x"), (None, None))
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.assertEqual(hostrun.claude_session(), (None, None))


class ServerCase(unittest.TestCase):
    """A real server on a free port; tests act as the human through the broker."""

    @classmethod
    def setUpClass(cls):
        cls.log_dir = Path(tempfile.mkdtemp())
        port = free_port()
        cls.srv = server.serve("127.0.0.1", port, server.find_shell(), cls.log_dir)
        cls.broker = cls.srv.broker
        cls.env = dict(os.environ, SHELL_SOCK_URL=f"http://127.0.0.1:{port}")
        cls.cwd = tempfile.mkdtemp()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def start(self, *args, stdin=None, env=None):
        """Start hostrun in the background; returns the Popen."""
        return subprocess.Popen([sys.executable, str(ROOT / "hostrun"), "--cwd", self.cwd, *args],
                                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=dict(self.env, **(env or {})))

    def wait_pending(self, cmd_part: str, timeout=10) -> server.Job:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for job in self.broker.pending():
                if cmd_part in job.cmd:
                    return job
            time.sleep(0.05)
        self.fail(f"no pending job containing {cmd_part!r}")

    def finish(self, proc, stdin=None):
        out, err = proc.communicate(stdin, timeout=30)
        return proc.returncode, out, err


class EndToEnd(ServerCase):
    def test_approved_passes_output_and_exit_code(self):
        p = self.start("echo out; echo err >&2; pwd; exit 3")
        self.broker.approve(self.wait_pending("echo out").id)
        code, out, err = self.finish(p)
        self.assertEqual((code, out), (3, f"out\n{self.cwd}\n"))
        self.assertEqual(err.splitlines(), [
            "hostrun: waiting for approval on the host",
            "hostrun: approved; running on the host (run limit 300s)",
            "err",
        ])

    def test_quiet_leaves_stderr_to_the_command(self):
        p = self.start("--quiet", "echo quiet-1; echo e >&2")
        self.broker.approve(self.wait_pending("quiet-1").id)
        self.assertEqual(self.finish(p), (0, "quiet-1\n", "e\n"))

    def test_denied_with_reason(self):
        p = self.start("git push")
        self.broker.deny(self.wait_pending("git push").id, "use git fetch instead")
        code, _, err = self.finish(p)
        self.assertEqual(code, 126)
        self.assertIn("use git fetch instead", err)

    def test_stdin_forwarded(self):
        p = self.start("--stdin", "tr a-z A-Z", stdin="hello\n")
        p.stdin.write("hello\n")
        p.stdin.close()
        self.broker.approve(self.wait_pending("tr a-z").id)
        out = p.stdout.read()
        p.wait(timeout=30)
        self.assertEqual((p.returncode, out), (0, "HELLO\n"))

    def test_output_streams_before_the_command_ends(self):
        p = self.start("echo first; sleep 3; echo second")
        self.broker.approve(self.wait_pending("echo first").id)
        started = time.monotonic()
        self.assertEqual(p.stdout.readline(), "first\n")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(p.stdout.read(), "second\n")
        p.wait(timeout=30)

    def test_timeout_kills_and_keeps_partial_output(self):
        p = self.start("--timeout", "1", "echo started; sleep 20")
        self.broker.approve(self.wait_pending("echo started").id)
        started = time.monotonic()
        code, out, _ = self.finish(p)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((code, out), (124, "started\n"))

    def test_kill_from_the_host(self):
        p = self.start("sleep 30")
        job = self.wait_pending("sleep 30")
        self.broker.approve(job.id)
        time.sleep(0.5)
        self.assertTrue(self.broker.kill(job.id))
        code, _, err = self.finish(p)
        self.assertEqual(code, 130)
        self.assertIn("stopped by the user", err)

    def test_running_job_killed_when_container_stops_hostrun(self):
        p = self.start("echo started; sleep 30; echo never")
        job = self.wait_pending("sleep 30")
        self.broker.approve(job.id)
        self.assertEqual(p.stdout.readline(), "started\n")
        p.terminate()  # what stopping Claude's background task does
        p.wait()
        deadline = time.monotonic() + 5
        while job.state == server.RUNNING and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(job.state, server.CANCELLED)
        self.assertIn("hostrun ended", job.reason)

    def test_default_and_max_run_limits(self):
        self.assertEqual(server.Job({"cmd": "x"}).timeout, 300)
        self.assertEqual(server.Job({"cmd": "x", "timeout": 99999}).timeout, 1800)

    def test_request_dropped_when_container_gives_up(self):
        p = self.start("echo never-run")
        job = self.wait_pending("echo never-run")
        p.kill()
        p.wait()
        deadline = time.monotonic() + 5
        while job.state == server.PENDING and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(job.state, server.CANCELLED)
        self.assertFalse(self.broker.approve(job.id))

    def test_parallel_jobs_run_side_by_side(self):
        a, b = self.start("sleep 2; echo a"), self.start("sleep 2; echo b")
        ja, jb = self.wait_pending("echo a"), self.wait_pending("echo b")
        self.broker.approve(ja.id)
        self.broker.approve(jb.id)
        started = time.monotonic()
        ra, rb = self.finish(a), self.finish(b)
        self.assertLess(time.monotonic() - started, 3.5)  # not 4s: they overlapped
        self.assertEqual((ra[1], rb[1]), ("a\n", "b\n"))

    def test_session_name_reaches_the_host(self):
        config = fake_claude_config({"type": "custom-title", "customTitle": "Fix [red]login[/red]"})
        p = self.start("echo session-1", env={"CLAUDE_CONFIG_DIR": config, "CLAUDE_CODE_SESSION_ID": SID})
        job = self.wait_pending("session-1")
        self.assertEqual((job.session, job.session_id), ("Fix [red]login[/red]", "0123abcd"))
        self.broker.approve(job.id)
        self.finish(p)
        self.assertEqual(server.Job({"cmd": "x", "session": "y" * 500}).session, "y" * 120)

    def test_name_reaches_the_host_on_one_line(self):
        p = self.start("--name", "push  the\nfix", "echo named-1")
        job = self.wait_pending("named-1")
        self.assertEqual(job.name, "push the fix")
        self.broker.approve(job.id)
        self.finish(p)
        self.assertEqual(server.Job({"cmd": "x", "name": "a\r\nb " + "y" * 99}).name, ("a b " + "y" * 99)[:40])
        self.assertEqual(server.Job({"cmd": "x"}).name, "")

    def test_audit_log_has_full_output(self):
        p = self.start("echo marker-123")
        self.broker.approve(self.wait_pending("marker-123").id)
        self.finish(p)
        (log,) = self.log_dir.glob("shell-sock-*.log")
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertTrue(any(e["stdout"] == "marker-123\n" and e["status"] == "done" for e in entries))


@unittest.skipIf(tui is None, "Textual not installed")
class Screen(ServerCase):
    """Drive the real screen with Textual's test pilot."""

    def run_app(self, scenario, size=(120, 40)):
        async def main():
            app = tui.ShellSockApp(self.broker, "test", "bash", "log")
            async with app.run_test(size=size) as pilot:
                await scenario(app, pilot)
        asyncio.run(main())

    async def until(self, pilot, check, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await pilot.pause(0.1)
            if check():
                return
        self.fail("condition not met in time")

    def test_y_needs_a_look_first_then_approves(self):
        p = self.start("echo from-screen")
        job = self.wait_pending("from-screen")

        async def scenario(app, pilot):
            await self.until(pilot, lambda: app.selected_id == job.id)
            await pilot.press("y")  # too soon after it appeared
            await pilot.pause(0.1)
            self.assertEqual(job.state, server.PENDING)
            await pilot.pause(tui.GRACE)
            await pilot.press("y")
            await self.until(pilot, lambda: job.state == server.DONE)

        self.run_app(scenario)
        self.assertEqual(self.finish(p)[:2], (0, "from-screen\n"))

    def test_c_copies_output_as_plain_text(self):
        p = self.start("printf '\\033[31mred\\033[0m line\\n'; echo to-stderr >&2")
        job = self.wait_pending("to-stderr")

        async def scenario(app, pilot):
            await self.until(pilot, lambda: app.selected_id == job.id)
            await pilot.pause(tui.GRACE)
            await pilot.press("y")
            await self.until(pilot, lambda: job.state == server.DONE)
            await pilot.press("c")
            await self.until(pilot, lambda: app.clipboard != "")
            self.assertEqual(sorted(app.clipboard.splitlines()), ["red line", "to-stderr"])

        self.run_app(scenario)
        self.finish(p)

    def test_your_own_pick_approves_at_once_but_a_jump_waits(self):
        p1, p2 = self.start("echo pick-one"), self.start("echo pick-two")
        j1, j2 = self.wait_pending("pick-one"), self.wait_pending("pick-two")

        async def scenario(app, pilot):
            await self.until(pilot, lambda: app.selected_id is not None)
            app.select(j1)
            await self.until(pilot, lambda: app.selected_id == j1.id)
            await pilot.press("tab")  # you move to it yourself
            await self.until(pilot, lambda: app.selected_id == j2.id)
            await pilot.press("y")  # works at once
            await self.until(pilot, lambda: j2.state == server.DONE)
            await self.until(pilot, lambda: app.selected_id == j1.id)  # the screen jumped here
            await pilot.press("y")  # so this is too soon
            await pilot.pause(0.1)
            self.assertEqual(j1.state, server.PENDING)
            await pilot.pause(tui.GRACE)
            await pilot.press("y")
            await self.until(pilot, lambda: j1.state == server.DONE)

        self.run_app(scenario)
        self.assertEqual(self.finish(p1)[:2], (0, "pick-one\n"))
        self.assertEqual(self.finish(p2)[:2], (0, "pick-two\n"))

    def test_queue_label_is_name_then_session_then_project(self):
        base = {"cmd": "true", "project": "workspace"}
        label = lambda **kw: tui.list_prompt(server.Job({**base, **kw})).plain
        self.assertIn("push fix branch", label(name="push fix branch", session="Some session"))
        self.assertIn("Some session", label(session="Some session"))
        self.assertIn("workspace", label())
        long = label(session="A very long session title that goes on")
        self.assertIn("A very long session…", long)
        self.assertNotIn("#", label(name="x"))

    def test_queue_scrolls_to_newest_request(self):
        self.addCleanup(lambda: [self.broker.deny(j.id) for j in self.broker.pending()])
        base = len(self.broker.jobs())  # the test server is shared, so earlier jobs may be listed

        async def scenario(app, pilot):
            options = app.query_one("#jobs", tui.OptionList)
            for i in range(30):
                self.broker.add(server.Job({"cmd": f"echo many-{i}"}))
            await self.until(pilot, lambda: options.option_count == base + 30 and options.max_scroll_y > 0)
            await self.until(pilot, lambda: options.scroll_y == options.max_scroll_y)
            first = app.selected_id
            options.scroll_home(animate=False)
            await pilot.pause(0.3)
            self.assertEqual(options.scroll_y, 0)  # no new request: it leaves your scrolling alone
            self.broker.add(server.Job({"cmd": "echo newest"}))
            await self.until(pilot, lambda: options.option_count == base + 31)
            await self.until(pilot, lambda: options.scroll_y == options.max_scroll_y)
            self.assertEqual(app.selected_id, first)  # scrolling never moves the selection

        self.run_app(scenario, size=(120, 20))

    def test_capital_y_approves_and_capital_n_denies(self):
        p1, p2 = self.start("echo caps-yes"), self.start("echo caps-no")
        j1, j2 = self.wait_pending("caps-yes"), self.wait_pending("caps-no")

        async def scenario(app, pilot):
            await self.until(pilot, lambda: app.selected_id is not None)
            app.select(j1)
            await pilot.pause(tui.GRACE + 0.1)
            await pilot.press("Y")
            await self.until(pilot, lambda: j1.state == server.DONE)
            app.select(j2)
            await pilot.pause(0.1)
            await pilot.press("N")
            await self.until(pilot, lambda: j2.state == server.DENIED)

        self.run_app(scenario)
        self.assertEqual(self.finish(p1)[:2], (0, "caps-yes\n"))
        self.assertEqual(self.finish(p2)[0], 126)

    def test_deny_with_reason_and_tab_between_active_jobs(self):
        p1, p2 = self.start("echo one"), self.start("echo two")
        j1, j2 = self.wait_pending("echo one"), self.wait_pending("echo two")

        async def scenario(app, pilot):
            await self.until(pilot, lambda: app.selected_id is not None)
            app.select(j1)
            await pilot.pause(0.1)
            await pilot.press("tab")
            await self.until(pilot, lambda: app.selected_id == j2.id)
            await pilot.press("r")
            await pilot.press(*"not now")
            await pilot.press("enter")
            await self.until(pilot, lambda: j2.state == server.DENIED)
            self.assertEqual(j2.reason, "not now")
            self.assertEqual(j1.state, server.PENDING)
            await self.until(pilot, lambda: app.selected_id == j1.id)  # jumped to the next waiting one
            await pilot.press("n")
            await self.until(pilot, lambda: j1.state == server.DENIED)

        self.run_app(scenario)
        code, _, err = self.finish(p2)
        self.assertEqual(code, 126)
        self.assertIn("not now", err)
        self.assertEqual(self.finish(p1)[0], 126)

    def test_whole_command_is_on_screen_however_long(self):
        from rich.console import Console
        # Reported: a long one-line `az repos pr create ...` showed only its first
        # 60 characters, so it would have been approved half unseen.
        long_line = ('az repos pr create --org https://dev.azure.com/example --project "Demo Project" '
                     '--repository demo --source-branch agents/937-a-very-long-branch-name '
                     '--title "A long title with many words in it (937)" --description @scratch/pr-937.md '
                     '--query "{id: pullRequestId, status: status}" -o json')
        commands = [long_line, long_line.replace(" --", " \\\n  --"),
                    "echo " + "x" * 300, "git status; " + long_line]
        squash = lambda text: "".join(text.split())
        job = server.Job({"cmd": long_line, "project": "demo"})
        for cmd in commands:
            job.cmd = cmd
            for exact in (False, True):
                for width in (40, 70, 120):
                    console = Console(width=width, record=True)
                    console.print(tui.detail(job, exact)[0])
                    with self.subTest(cmd=cmd[:30], exact=exact, width=width):
                        self.assertIn(squash(cmd), squash(console.export_text()))

        # And on the real screen, in a narrow window.
        p = self.start(long_line)
        pending = self.wait_pending("pullRequestId")

        async def scenario(app, pilot):
            await self.until(pilot, lambda: app.selected_id == pending.id)
            await pilot.pause(0.3)
            box = app.query_one("#info")
            shown = "".join(strip.text for strip in box.render_lines(box.region.reset_offset))
            self.assertIn(squash(long_line), squash(shown))
            self.broker.deny(pending.id, "test")

        self.run_app(scenario, size=(90, 50))
        self.finish(p)

    def test_session_name_shown_as_plain_text(self):
        from rich.console import Console
        job = server.Job({"cmd": "true", "project": "demo", "session": "Fix [red]login[/red]",
                          "session_id": "0123abcd"})
        console = Console(width=120, record=True)
        console.print(tui.detail(job, False)[0])
        self.assertIn("claude: Fix [red]login[/red] · 0123abcd", " ".join(console.export_text().split()))

    def test_output_shows_live_on_screen(self):
        p = self.start("echo live-line; sleep 2")
        job = self.wait_pending("live-line")

        async def scenario(app, pilot):
            await self.until(pilot, lambda: app.selected_id == job.id)
            self.broker.approve(job.id)
            log = app.query_one("#out")
            await self.until(pilot, lambda: any("live-line" in str(line.text) for line in log.lines))
            self.assertEqual(job.state, server.RUNNING)

        self.run_app(scenario)
        self.finish(p)


if __name__ == "__main__":
    unittest.main()
