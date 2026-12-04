## Running commands on the host (shell-sock)
`.shell-sock/hostrun '<bash command>'`, run from the project root, asks the human to run a bash command on their Windows host (Git Bash). It runs only if they approve it in their shell-sock window.
- Use it only when the work needs the host: real credentials, `git push`, host-only tools. Everything else stays in the container.
- This project's rules still apply. Anything they keep from agents (files, data, secrets) stays off-limits through hostrun too.
- It runs in the host folder that matches your current directory (`.shell-sock/hostrun --where` shows it).
- Give each request a short label, two to four words, with `--name`, e.g. `.shell-sock/hostrun --name 'push fix branch' 'git push'`. The human's queue lists requests by it.
- **Always run it in the background** (Bash `run_in_background: true`). The human may be busy and take up to an hour to answer. You are told when it finishes, so carry on with other work or wait, but don't poll. In the foreground, your Bash timeout kills the request after at most 10 minutes.
- Its stderr says where the request stands: `hostrun: waiting for approval on the host`, then `hostrun: approved; running on the host` once the human said yes. Read the latest of these lines before telling the human it is still waiting. No "approved" line means it really is still waiting.
- Once approved, a command may run for 5 minutes. Pass `--timeout SECONDS` (up to 1800) for longer jobs, such as builds.
- **You can stop a request yourself**, waiting or running: stop its background task. The host then kills the command. Do this when it runs far longer than it should, or when you no longer need it.
- Exit code 125 means the server couldn't be reached, and stderr says why. Tell the human rather than retrying in a loop.
- Exit code 126 means denied, and the reason, if any, is on stderr. Don't resend a denied command unchanged.
- On the host, `$USER` is empty (use `$USERNAME`), and Windows may block `hostname` and `sort`.
- `.shell-sock/hostrun --help` has the rest.
