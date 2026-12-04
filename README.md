# shell-sock

Lets Claude in a dev container ask to run a bash command on the Windows host.
A human approves or denies each command in a terminal app on the host.
Approved commands run in Git Bash, and their stdout and stderr stream back to the container as they print. The exit code is passed on at the end.

```
container: hostrun "git push"  ──HTTP──►  host: queued in the shell-sock screen
                               ◄────────  approved → runs in Git Bash, output streams back
```

| File | Runs on | What it does |
| ---- | ------- | ------------ |
| `server.py` | host | Engine: queues requests, runs the approved ones. Standard library only |
| `tui.py` | host | The screen: the queue and the selected job's command and live output (uses [Textual](https://textual.textualize.io/)) |
| `readable.py` | host | Makes commands easy to read: line breaks, and lint from [ShellCheck](https://www.shellcheck.net/) |
| `hostrun` | container | Sends one command, passes its output through, exits with its exit code. Standard library only |

## Start it (host)

The screen needs a real Windows console. Use **Windows Terminal** (a Git Bash tab is fine) or the **VS Code terminal**.
Plain Git Bash (mintty) can't run it, and the server refuses to start there.

```bash
cd ~/Projects/Epoka/shell-sock
uv run server.py
```

uv installs Textual and ShellCheck the first time. The server listens on `127.0.0.1:7777` (`--port` changes it).
While it isn't running, `hostrun` fails at once with exit code 125.
If it can't find Git Bash, set `SHELL_SOCK_BASH` to the full path of `bash.exe`.

## The screen

```
╭─ Queue ────────────────────────────────╮╭─ Command ────────────────────────────────────────────────╮
│ ▸ push vm-infra       running 12s      ││  WAITING FOR YOU (2s)   y approve · n deny · r deny ...   │
│ ✓ Gateway retry fix   exit 0           ││                                                          │
│ ? build quote PDF     waiting 2s       ││ $ cd /workspace/epoka-quote &&                           │
│                                        ││   rm -rf $BUILD_DIR/* &&                                 │
│                                        ││   npm run build 2>&1 | tee build.log                     │
│                                        ││                                                          │
│                                        ││   line breaks added for reading · v shows the exact text │
│                                        ││                                                          │
│                                        ││ name:   build quote PDF                                  │
│                                        ││ wd:     C:/Users/.../Projects/Epoka/epoka-quote          │
│                                        ││ from:   epoka-quote · container a0272767c506 · #6 · ...  │
│                                        ││ claude: Quote PDF layout fixes · 4f1c9a2e                │
│                                        ││ lint:                                                    │
│                                        ││   ⚠ SC2115 $BUILD_DIR/* Use "${var:?}" to ensure ...     │
│                                        │╰──────────────────────────────────────────────────────────╯
│                                        │╭─ Output ─────────────────────────────────────────────────╮
╰────────────────────────────────────────╯╰──────────────────────────────────────────────────────────╯
 y Approve  n Deny  r Deny + reason  k Kill  v Exact text  tab Next active  q Quit
```

| Key | Does |
| --- | ---- |
| Tab / Shift+Tab | Next / previous job that is waiting or running |
| Up / Down | Move through all jobs, finished ones included |
| `y` | Approve the selected job |
| `n` | Deny it |
| `r` | Deny it and type a reason. Claude gets your text (for example `use fetch, not push`) |
| `k` | Kill the selected running job |
| `v` | Switch between the readable command and the exact text sent |
| `c` | Copy the selected job's output to the clipboard, as plain text |
| `q` | Quit. Press it twice if jobs are waiting or running; they're stopped |

The letter keys work in upper case too, so Caps Lock doesn't get in the way.
The queue scrolls to the bottom whenever a new request arrives, so the newest is always in view. The selected job doesn't change.
The screen takes over the mouse, so normal click-and-drag doesn't select text. Hold Shift while you drag to select what is on screen (Windows Terminal and the VS Code terminal), or press `c` for the whole output.

- **Readable commands:** commands get bash colouring. A command with a line longer than 60 characters is broken into lines after each `&&`, `||` and `;`. A pipeline (`|`) is split only if its line is still too long.
  Labels like `wd:` keep their values aligned beside them when the window is narrow.
  Breaks are added only where bash reads a newline the same way, and never inside quotes, `$(...)`, `[[...]]` or comments. If the command holds anything unclear (a here-document, an unbalanced quote), it is shown exactly as sent.
  A tag says when breaks were added, and `v` shows the exact text.
- **Queue labels:** each job is listed by the short name the agent gave with `hostrun --name`.
  Without one, it's the Claude session's name, and without that, the project folder. The first 20 characters show; the `name:` line has all of it (up to 40).
  The job number is on the `from:` line.
- **Which Claude session asked:** the `claude:` line shows the session's name (your rename if you gave it one, otherwise the title Claude Code made up) and the start of its session id. `hostrun` reads both from the session's transcript in the container. A brand-new session may not have a name yet.
- **Lint:** ShellCheck checks every command when it arrives and lists each finding with the part of the command it's about.
  Findings are advice only and don't block approval. "Variable not assigned" (SC2154) is left out, because a one-line command's variables come from the host.
- **New requests** ring the terminal bell and show a notice. The header counts how many are waiting and running.
- **A job you pick yourself** (arrow keys, Tab or a click) can be approved with `y` at once.
- **A job the screen picked for you waits a second before `y` works.** That is the first request when nothing is selected, and the next waiting job the selection jumps to after you answer.
  So a double tap, or a request that just arrived, can't be approved unseen.
- **Several agents at once:** each request is its own job. Approved jobs run in parallel, and each job keeps its own output, so nothing mixes.
- **Nothing is hidden in a command.** Control characters and invisible Unicode show as escapes (for example `\x1b`).
- **Claude can stop a request itself**, by stopping the background task that runs `hostrun`. So can you, with Esc in Claude.
  The server sees the connection drop: a waiting job is dropped, and a running one is killed on the host and shows as cancelled.
- **History:** the screen keeps the last 100 finished jobs. Waiting and running jobs always stay. Everything is gone when you quit.
- **Log:** one file per day in `~/.shell-sock/` (`shell-sock-YYYY-MM-DD.log`), with every request, your answer and the full output as one JSON line each.
  Files older than 30 days are deleted. `--log-dir` picks another folder.

## Using it from a container

```bash
hostrun 'git status'                         # runs in the host folder matching your current dir
hostrun --name 'push fix branch' 'git push'  # a few words for the queue (default: the Claude session's name)
hostrun --cwd /workspace/other 'ls'          # another mounted folder, translated to its host path
hostrun --cwd C:/Users/me 'ls'               # a host path, used as given
printf 'data' | hostrun --stdin 'cat > x'    # send stdin to the command
hostrun --timeout 1800 'npm run build'       # run limit after approval: default 300 s (5 min), max 1800 s (30 min)
hostrun --where                              # host path of the current dir, no approval needed
hostrun --mounts                             # every container folder that maps to a host folder
```

The host folder comes from `/proc/self/mountinfo`, so no setup is needed.
It works for any folder bind-mounted from a Windows drive.

The output streams through `hostrun`, so it behaves like any other Bash command.
`hostrun` also writes status lines to stderr: `hostrun: waiting for approval on the host` when the request is queued, and `hostrun: approved; running on the host (run limit 300s)` once you approve.
So Claude can tell from a background run's partial output whether it's still waiting or already running. `--quiet` leaves them out.
In the foreground, Claude reads the output when the command ends. In the background, it can check the partial output while it runs.
Large output is cut the same way as for any other command.

**Waiting for you:** a request waits up to 60 minutes for your answer, and the screen shows how long is left.
Claude should always run `hostrun` in the background. Its Bash tool then has no time limit, and Claude is told when the command finishes.
In the foreground, Claude's Bash timeout (2 minutes by default, 10 at most) would kill `hostrun` and cancel the request.
The installed memory text tells Claude to use the background.

If the server can't be reached, `hostrun` gives up within 10 seconds with exit code 125.
It says whether the name doesn't resolve, nothing answers (no route from this container) or nothing is listening (the server isn't running).

Exit codes: the command's own code, or 124 (timed out on the host), 125 (server unreachable or error), 126 (denied), 130 (cancelled or killed).

`SHELL_SOCK_URL` overrides the server address (default `http://host.docker.internal:7777`).

## Adding it to a project

```bash
python3 install_into.py /path/to/my_project          # install, or update after shell-sock changed
python3 install_into.py --remove /path/to/my_project # take it out again
```

On Windows, use `python` or `uv run install_into.py` instead of `python3`.
It works the same from the host and from the shared sandbox (`/workspace/<name>`).

It adds two files to the project and changes nothing that is tracked:

| File | What it is |
| ---- | ---------- |
| `.shell-sock/hostrun` | A copy of `hostrun`. It sits inside the repo, so the project's dev container sees it with no new mount |
| `CLAUDE.local.md` | A marked block with the text of [claude-memory.md](claude-memory.md). Claude Code loads this file in every session in the project. Anything else in the file is kept |

Both are listed in the checkout's own `.git/info/exclude`, so git ignores them and they're never committed or pushed: colleagues don't get them.
If `CLAUDE.local.md` is already tracked in the repo, the installer refuses.

- **The project's container needs `python3`.** Claude starts knowing about `hostrun` in its next new session.
- **The copy doesn't update by itself.** Run the installer again after changing `hostrun` or `claude-memory.md`.

## Security

- **An approved command runs with your full Windows rights.** Read it before pressing `y`.
  Text inside a project (issues, files, web pages) can steer Claude into asking for something harmful.
- **Output goes back into the container.** Approving `cat .env` puts that secret in the container.
- **Any container on this machine can reach the port, and nothing else is checked.** The name, project, container and session labels come from the container and could be faked. Your approval is the only gate.
- **The log keeps output for 30 days.** Anything a command printed, secrets included, stays in `~/.shell-sock/` that long.
- **This folder is mounted into the sandbox and writable there.** A container could edit `server.py`, `tui.py` or `readable.py` to approve everything, or to show a command differently from what runs.
  Check `git status` and `git diff` here before starting the server.

## Tests

```bash
uv run --no-project --with 'textual>=8,<9' --with 'shellcheck-py>=0.10,<1' python -m unittest discover -s tests -v
```

With plain `python3 -m unittest discover -s tests`, the screen and lint tests are skipped.
