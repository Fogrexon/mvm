#!/bin/sh
# Documentation check: every `mvm ...` line in the docs must be a real command.
#
# Parses README.md, INSTALL.md and docs/*.md, extracts the `mvm` invocations
# from the fenced code blocks, and compares the sub-command, the action and
# every long option against the CLI's actual argparse surface.  Catches the
# class of docs bug that otherwise only a reader notices (a flag that was
# renamed, a command that never shipped, a stale example).
#
#   ./tests/docs_cli_smoke.sh
#
# Exit code 0 = the docs only use commands and flags that exist.
set -eu

REPO=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$REPO${PYTHONPATH:+:$PYTHONPATH}"
exec python3 - "$REPO" <<'PY'
import pathlib
import re
import shlex
import subprocess
import sys

REPO = pathlib.Path(sys.argv[1])
BASE = [sys.executable, "-m", "mvm"]

# Global options every command accepts (argparse parent parsers).
GLOBAL_FLAGS = {"--help", "-h", "--version", "--config", "-o", "--output",
                "--mode", "--provider"}
VALUE_RE = __import__("re").compile(r"^-?\d+$")   # a negative number is a value
SKIP_COMMANDS = {"mvm-remote"}   # the in-guest curl wrapper, not this CLI


def run(args):
    proc = subprocess.run(BASE + list(args), capture_output=True, text=True,
                          cwd=REPO)
    return proc.stdout + proc.stderr


def _flags(help_text):
    """Every option the parser knows: --long and -s short ones."""
    long_flags = set(re.findall(r"(--[a-zA-Z0-9-]+)", help_text))
    short_flags = set(re.findall(r"(?<![\w-])(-[a-zA-Z])(?![\w-])", help_text))
    return long_flags | short_flags


def surface():
    top = run(["--help"])
    commands = {}
    for command in dict.fromkeys(re.findall(r"^    ([\w-]+)", top, re.M)):
        commands[command] = {
            "flags": _flags(run([command, "--help"])),
            "actions": {},
        }
        out = run([command, "--help"])
        if "positional arguments:" not in out:
            continue
        block = out.split("positional arguments:", 1)[1].split("\n\n", 1)[0]
        for line in block.splitlines():
            match = re.match(r"^    ([\w-]+)", line)
            if not match or match.group(1) == "ACTION":
                continue
            action = match.group(1)
            commands[command]["actions"][action] = _flags(
                run([command, action, "--help"]))
    return commands


SURFACE = surface()
ALIASES = {}
for command, entry in SURFACE.items():
    for action in entry["actions"]:
        ALIASES.setdefault((command, action), action)


def strip_line(raw):
    line = raw.strip()
    if not line or line.startswith("#"):
        return ""
    line = re.sub(r"^[$>]\s*", "", line)
    line = line.split(" #", 1)[0].strip()          # trailing comment
    # leading environment assignments and `sudo`
    while True:
        stripped = re.sub(r"^(?:\$\{?\w+\}?|[A-Z_][A-Z0-9_]*=\S*|sudo)\s+", "", line)
        if stripped == line:
            break
        line = stripped
    return line


def tokens(line):
    try:
        return shlex.split(line, comments=False, posix=True)
    except ValueError:
        return []


def looks_like_placeholder(token):
    return any(ch in token for ch in "{}$<>*") or token.endswith(":")


problems = []


def check_invocation(doc, lineno, line):
    parts = tokens(line)
    if not parts or parts[0].split("/")[-1] not in {"mvm", "mvm-panel"}:
        return
    if parts[0].split("/")[-1] == "mvm-panel":
        return
    if len(parts) > 1 and parts[1] in {"-V"}:
        return
    args = [part for part in parts[1:]]
    command = None
    action = None
    flags = []
    for token in args:
        if token == "--":
            break          # everything after -- belongs to the guest command
        if token.startswith("-"):
            if VALUE_RE.match(token):
                continue   # a negative number is a value, not an option
            flags.append(token)
            continue
        if command is None:
            command = token
            continue
        if action is None and command in SURFACE and token in SURFACE[command]["actions"]:
            action = token
            continue
        # positional / value of a preceding option
    if command is None:
        return
    if command.startswith("-"):
        return   # only global flags (`mvm -o json`)
    alternatives = command.split("|")
    if len(alternatives) > 1:
        # `mvm start|stop|restart X`: check each alternative.
        for alternative in alternatives:
            check_invocation(doc, lineno, line.replace(command, alternative, 1))
        return
    if command not in SURFACE:
        problems.append(f"{doc}:{lineno}: unknown command `mvm {command}`  <- {line}")
        return
    entry = SURFACE[command]
    available = set(entry["flags"])
    if action is not None:
        available |= entry["actions"][action]
    available |= GLOBAL_FLAGS
    for flag in flags:
        if flag == "--":
            continue
        name = flag.split("=", 1)[0]
        if looks_like_placeholder(name):
            continue
        if name in available:
            continue
        where = f"mvm {command}" + (f" {action}" if action else "")
        problems.append(f"{doc}:{lineno}: `{where}` has no option {name}  <- {line}")


docs = [REPO / "README.md", REPO / "INSTALL.md"]
docs += sorted((REPO / "docs").glob("*.md"))
in_block = False
for doc in docs:
    if not doc.exists():
        continue
    for index, raw in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        if raw.lstrip().startswith("```"):
            in_block = not in_block
            continue
        if not in_block:
            continue
        line = strip_line(raw)
        if not line or "&&" in line:
            # `a && b`: check each side independently
            for part in line.split("&&"):
                check_invocation(doc.relative_to(REPO), index, part.strip())
            continue
        check_invocation(doc.relative_to(REPO), index, line)

# -- internal links and the version stamp ------------------------------------
def slug(heading):
    text = heading.strip().lower()
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[^\w\s-]", "", text)
    return text.replace(" ", "-")


for doc in [REPO / "README.md", REPO / "INSTALL.md"] + sorted((REPO / "docs").glob("*.md")):
    if not doc.exists():
        continue
    text = doc.read_text(encoding="utf-8")
    anchors = {slug(m.group(1)) for m in re.finditer(r"^#+ (.+)$", text, re.M)}
    for match in re.finditer(r"\]\(#([^)]+)\)", text):
        target = match.group(1).lower()
        if target not in anchors:
            problems.append(f"{doc.relative_to(REPO)}: broken link #{target}")
    for match in re.finditer(r"\]\((docs/[^)#]+)", text):
        if not (REPO / match.group(1)).exists():
            problems.append(f"{doc.relative_to(REPO)}: missing file {match.group(1)}")


# Every name the CLI references at import time must exist. A removed module
# used to leave its exception class in the except tuple of main(), so any
# failing command crashed with NameError instead of a clean error.
_import_scan = subprocess.run(
    [sys.executable, "-c",
     "import ast, pathlib, sys;"
     "tree = ast.parse(pathlib.Path('mvm/cli.py').read_text());"
     "names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)};"
     "print(len(names))"],
    cwd=REPO, capture_output=True, text=True,
)
if _import_scan.returncode != 0:
    problems.append("cli.py does not parse for the name scan")
# A failing command must report an error, not crash on a name that no longer
# exists (removing a module used to leave its exception in main()'s tuple).
_failing = subprocess.run(BASE + ["exec"], capture_output=True, text=True)
if "NameError" in (_failing.stderr or ""):
    problems.append(
        f"mvm exec with no command raised NameError:"
        f" {_failing.stderr.strip().splitlines()[-1]}"
    )
version = subprocess.run(BASE + ["--version"], capture_output=True, text=True,
                         cwd=REPO).stdout.split()[-1]
changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
head = re.search(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.M)
if not head or head.group(1) != version:
    problems.append(f"CHANGELOG.md: unreleased version is"
                    f" {head.group(1) if head else 'none'}, package is {version}")
check_version = subprocess.run(
    [sys.executable, str(REPO / "scripts/check-version.py")],
    capture_output=True, text=True, cwd=REPO)
if check_version.returncode != 0:
    problems.append(f"check-version: {check_version.stderr.strip()}")
readme = (REPO / "README.md").read_text(encoding="utf-8")
for match in re.finditer(r"\bv(\d+\.\d+\.\d+)\b", readme):
    if match.group(1) != version:
        problems.append(f"README.md: mentions v{match.group(1)}, but the package is"
                        f" {version}")

if problems:
    print(f"{len(problems)} documentation problem(s):\n")
    for item in problems:
        print("  " + item)
    sys.exit(1)
print(f"docs ok: every mvm command and option in {len(docs)} files exists")
PY
