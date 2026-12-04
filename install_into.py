#!/usr/bin/env python3
"""Give a project's Claude the `hostrun` command. Personal: nothing gets committed.

    python3 install_into.py <project folder>            install, or update after shell-sock changed
    python3 install_into.py --remove <project folder>   take it out again

On Windows use `python` or `uv run install_into.py` instead of `python3`.

It puts two things in the project and hides both from git with the checkout's
own `.git/info/exclude` (personal, never committed or pushed):
  .shell-sock/hostrun   a copy of hostrun, inside the repo, so the dev container
                        sees it without any new mount
  CLAUDE.local.md       a marked block telling Claude the command exists; Claude
                        Code loads this file in every session in the project
Standard library only.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BEGIN = "<!-- shell-sock: added by shell-sock/install_into.py; personal, hidden from git in .git/info/exclude -->"
END = "<!-- /shell-sock -->"
EXCLUDES = ["/.shell-sock/", "/CLAUDE.local.md"]


def git(project: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(project), *args], capture_output=True, text=True)


def strip_block(text: str) -> str:
    start = text.find(BEGIN)
    if start == -1:
        return text
    end = text.find(END, start)
    end = len(text) if end == -1 else end + len(END)
    return (text[:start].rstrip("\n") + "\n" + text[end:].lstrip("\n")).strip("\n")


def main(argv: list[str]) -> int:
    remove = bool(argv) and argv[0] == "--remove"
    if remove:
        argv = argv[1:]
    if len(argv) != 1:
        print(__doc__.strip())
        return 2
    project = Path(argv[0]).resolve()
    if git(project, "rev-parse", "--git-dir").returncode != 0:
        print(f"Not a git checkout: {project}", file=sys.stderr)
        return 1
    if git(project, "ls-files", "--error-unmatch", "CLAUDE.local.md").returncode == 0:
        print("CLAUDE.local.md is tracked in this repo, so a personal block there would be committed.\n"
              f"Add the text of {HERE / 'claude-memory.md'} somewhere personal by hand instead.", file=sys.stderr)
        return 1

    exclude = Path(git(project, "rev-parse", "--git-path", "info/exclude").stdout.strip())
    if not exclude.is_absolute():
        exclude = project / exclude
    memory = project / "CLAUDE.local.md"
    tool_dir = project / ".shell-sock"

    # CLAUDE.local.md: replace our block, keep anything else that is in there.
    rest = strip_block(memory.read_text(encoding="utf-8")) if memory.exists() else ""
    if remove:
        if rest:
            memory.write_text(rest + "\n", encoding="utf-8")
        elif memory.exists():
            memory.unlink()
        shutil.rmtree(tool_dir, ignore_errors=True)
    else:
        block = f"{BEGIN}\n{(HERE / 'claude-memory.md').read_text(encoding='utf-8').strip()}\n{END}"
        memory.write_text((rest + "\n\n" if rest else "") + block + "\n", encoding="utf-8")
        tool_dir.mkdir(exist_ok=True)
        shutil.copy2(HERE / "hostrun", tool_dir / "hostrun")
        (tool_dir / "hostrun").chmod(0o755)

    # .git/info/exclude: our two lines, once.
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    lines = [line for line in lines if line not in EXCLUDES and line != "# shell-sock (personal)"]
    if not remove:
        lines += ["# shell-sock (personal)", *EXCLUDES]
    elif memory.exists():  # the person's own notes stay in there, and stay personal
        lines += ["# shell-sock (personal)", "/CLAUDE.local.md"]
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("\n".join(lines) + "\n", encoding="utf-8")

    status = git(project, "status", "--porcelain", "--", ".shell-sock", "CLAUDE.local.md").stdout.strip()
    if status and not remove:
        print(f"Warning: git still sees these, check .gitignore rules:\n{status}", file=sys.stderr)
    if remove:
        print(f"Removed shell-sock from {project}")
    else:
        print(f"Installed into {project}\n"
              f"  .shell-sock/hostrun  copy of hostrun\n"
              f"  CLAUDE.local.md      memory block for Claude\n"
              f"Both are hidden from git via {exclude}. New Claude sessions there will know about hostrun.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
