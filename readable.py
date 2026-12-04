"""Make a command easy to read before it is approved: line breaks and lint.

`pretty()` only ever inserts line breaks (and drops the spaces right after an
operator), and only at points where bash treats a newline the same way: after
a top-level `&&`, `||`, `|`, `;`. Quotes, `$(...)`, backticks, `${...}`,
`(...)`, `[[...]]` and comments are left alone. If the scanner meets anything
it doesn't understand (here-documents, unbalanced quotes), it returns the
command unchanged. Standard library only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

WIDTH = 60  # commands with a line longer than this get broken up
INDENT = "  "

_OPENERS = {"'": "'", '"': '"', "`": "`", "$(": ")", "(": ")", "${": "}", "[[": "]]"}


def pretty(cmd: str, width: int = WIDTH) -> str:
    if all(len(line) <= width for line in cmd.splitlines()):
        return cmd
    out: list[str] = []
    stack: list[str] = []  # closers we are waiting for
    i, n = 0, len(cmd)

    def at_word_start(pos: int) -> bool:
        return pos == 0 or cmd[pos - 1] in " \t\n;&|()"

    while i < n:
        c = cmd[i]
        top = stack[-1] if stack else None

        if top == "'":  # nothing is special inside single quotes
            out.append(c)
            if c == "'":
                stack.pop()
            i += 1
            continue
        if c == "\\":
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if top == '"':
            if c == '"':
                stack.pop()
                out.append(c)
                i += 1
            elif cmd.startswith("$(", i) or cmd.startswith("${", i):
                stack.append(_OPENERS[cmd[i:i + 2]])
                out.append(cmd[i:i + 2])
                i += 2
            elif c == "`":
                stack.append("`")
                out.append(c)
                i += 1
            else:
                out.append(c)
                i += 1
            continue

        # Unquoted text, at the top level or inside $( ), ( ), ` `, ${ }, [[ ]].
        if top is not None and cmd.startswith(top, i) and (top != "]]" or at_word_start(i)):
            stack.pop()
            out.append(top)
            i += len(top)
            continue
        opener = next((o for o in ("$(", "${", "[[") if cmd.startswith(o, i)), None)
        if opener == "[[" and not at_word_start(i):
            opener = None
        if opener is None and c in "'\"`(":
            opener = c
        if opener:
            stack.append(_OPENERS[opener])
            out.append(opener)
            i += len(opener)
            continue
        if c == "#" and at_word_start(i):  # comment: copy to end of line
            end = cmd.find("\n", i)
            end = n if end == -1 else end
            out.append(cmd[i:end])
            i = end
            continue
        if stack:
            out.append(c)
            i += 1
            continue

        # Top level: the only place we break lines.
        if cmd.startswith("<<", i) and not cmd.startswith("<<<", i):
            return cmd  # here-document: too easy to get wrong
        op = next((o for o in ("&&", "||", "|&", ";;", ";&", ";", "|") if cmd.startswith(o, i)), None)
        if op == "|" and i > 0 and cmd[i - 1] == ">":
            op = None  # `>|` is a redirection, not a pipe
        if op is None:
            out.append(c)
            i += 1
            continue
        out.append(op)
        i += len(op)
        j = i
        while j < n and cmd[j] in " \t":
            j += 1
        if j >= n or cmd[j] in "\n#":
            continue  # already at a line end, or a comment follows
        kind = "new" if op.startswith(";") else "pipe" if op in ("|", "|&") else "cont"
        out.append(_Break(kind, cmd[i:j]))
        i = j
    if stack:
        return cmd  # unbalanced: show it exactly as sent
    return _assemble(out, width)


class _Break:
    """A place where a line break may go. `gap` is the original whitespace there."""

    def __init__(self, kind: str, gap: str):
        self.kind, self.gap = kind, gap  # kind: new (after ;), cont (after && ||), pipe


def _assemble(pieces: list, width: int) -> str:
    """Always break after ; && ||. Break a pipeline only when its line is still too long."""
    lines: list[tuple[str, list]] = []
    indent, current = "", []
    for piece in pieces:
        if isinstance(piece, _Break) and piece.kind != "pipe":
            lines.append((indent, current))
            indent, current = ("" if piece.kind == "new" else INDENT), []
        else:
            current.append(piece)
    lines.append((indent, current))

    result = []
    for indent, parts in lines:
        flat = indent + "".join(p.gap if isinstance(p, _Break) else p for p in parts)
        if len(flat) <= width or not any(isinstance(p, _Break) for p in parts):
            result.append(flat)
        else:
            result.append(indent + "".join("\n" + indent + INDENT if isinstance(p, _Break) else p for p in parts))
    return "\n".join(result)


def _shellcheck() -> str | None:
    found = shutil.which("shellcheck")
    if found:
        return found
    for folder in ("bin", "Scripts"):  # installed into the uv environment
        for name in ("shellcheck", "shellcheck.exe"):
            candidate = Path(sys.executable).parent.parent / folder / name
            if candidate.exists():
                return str(candidate)
    return None


SHELLCHECK = _shellcheck()
# SC2154: "referenced but not assigned". A one-liner's variables come from the
# host environment, so this would fire on nearly every command.
IGNORE = "SC2154"


def lint(cmd: str) -> list[dict] | None:
    """ShellCheck findings for a command, or None when ShellCheck isn't available.

    Each finding: level (error/warning/info/style), code, message, and the
    piece of the command it is about.
    """
    if SHELLCHECK is None:
        return None
    try:
        proc = subprocess.run(
            [SHELLCHECK, "--shell=bash", "--format=json1", f"--exclude={IGNORE}", "-"],
            input=cmd.encode(), capture_output=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        comments = json.loads(proc.stdout or b"{}").get("comments", [])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    lines = cmd.splitlines() or [""]
    found = []
    for c in comments:
        snippet = ""
        if c.get("line") == c.get("endLine") and 0 < c.get("line", 0) <= len(lines):
            snippet = lines[c["line"] - 1][c["column"] - 1:c["endColumn"] - 1]
        found.append({"level": c.get("level", "info"), "code": f"SC{c.get('code')}",
                      "message": c.get("message", ""), "snippet": snippet})
    return found
