# shell-sock

Gate for running container-requested bash commands on the Windows host. See README.md.

- `server.py` (engine), `readable.py` (line breaks, ShellCheck) and `tui.py` (screen) run on the host. `hostrun` runs in containers.
- `server.py`, `readable.py` and `hostrun` use the standard library only. The only dependencies are Textual (used by `tui.py`) and shellcheck-py (the ShellCheck program).
- This is the approval gate. Any change that could run a command without a human approving that exact job, or show it differently from what runs, is a security bug.
- `readable.pretty()` may only add line breaks where bash reads them the same way. The `Pretty` tests run each sample both ways and compare. Add a sample for every case you touch.
- Screen text is built from `rich.text.Text` pieces, never markup strings, so request data can't inject styling.
- Run the tests after every change: `uv run --no-project --with 'textual>=8,<9' --with 'shellcheck-py>=0.10,<1' python -m unittest discover -s tests -v`
