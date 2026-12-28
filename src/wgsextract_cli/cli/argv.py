"""Recognize startup arguments before constructing the command parser."""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Literal

from wgsextract_cli import __version__

if TYPE_CHECKING:
    from argparse import ArgumentParser

_VERSION_TEXT = f"wgsextract {__version__}"


def register_version(parser: ArgumentParser) -> None:
    parser.add_argument("--version", action="version", version=_VERSION_TEXT)


def show_version() -> None:
    try:
        (sys.stdout or sys.stderr).write(_VERSION_TEXT + "\n")
    except (AttributeError, OSError):
        # Match argparse when stdout is unavailable or the pipe closes.
        pass
    raise SystemExit(0)


def version_only(argv: Sequence[str]) -> bool:
    # Match the plain query and the config prefix supplied by the desktop
    # launcher. Leave abbreviations, other options and errors to argparse.
    match argv:
        case ["--version"]:
            return True
        case [option, "--version"]:
            return option.startswith("--config=")
        case ["--config", path, "--version"]:
            return not path.startswith("-")
        case _:
            return False


def config_path_from_argv(argv: Sequence[str]) -> str | None:
    """Read the config path before argparse loads its defaults."""
    found = None
    for index, token in enumerate(argv):
        if token == "--":
            break
        option, separator, value = token.partition("=")
        # --co and longer are the unambiguous global prefixes of --config.
        if option not in {"--co", "--con", "--conf", "--confi", "--config"}:
            continue
        if not separator and index + 1 < len(argv):
            found = argv[index + 1]
        elif separator:
            found = value
    return found


Shell = Literal["posix", "powershell", "cmd"]
_SHELL_LABELS: Mapping[Shell, str] = {
    "posix": "for sh, bash or zsh",
    "powershell": "for PowerShell",
    "cmd": "for Command Prompt",
}
_POSIX_SAFE = re.compile(r"[\w@%+=:,./-]+", re.ASCII)
_WINDOWS_SAFE = re.compile(r"[\w+=:./\\-]+", re.ASCII)
# PowerShell splits an unquoted -name.x or -name:x in two.
_POWERSHELL_SPLITS = re.compile(r"-.*[.:]")
_POWERSHELL_QUOTES = str.maketrans(
    {quote: quote * 2 for quote in "'\u2018\u2019\u201a\u201b"}
)
# Command Prompt expands %NAME% even in quotes and has no reliable escape for it,
# and a quote inside an argument ends its quoting.
_CMD_UNQUOTABLE = re.compile(r'[%"\r\n]')
# Windows PowerShell passes these on changed: a quote or an empty argument, and a
# final backslash after a space.
_POWERSHELL_UNQUOTABLE = re.compile(r'.*".*|\s*|.*\s.*\\', re.DOTALL)
_PLACEHOLDER = "..."


def use_instead(argv: Sequence[str], shell: Shell | None = None) -> str:
    """Tell the user to run ``argv``. Arguments that need quoting are quoted for
    ``shell`` (by default, the one this program was started from), which is then
    named. One that can't be quoted safely there is left for the user to fill in."""
    if shell is None:
        if all(_WINDOWS_SAFE.fullmatch(arg) and "\\" not in arg for arg in argv):
            shell = "posix"  # No quoting, so the shell doesn't matter.
        else:
            shell = current_shell()
    words = [_shell_word(arg, shell) for arg in argv]
    command = " ".join(words)
    if words == list(argv):
        return f"Use '{command}' instead."
    note = ""
    if any(_unquotable(arg, shell) for arg in argv):
        note = (
            f"\nReplace {_PLACEHOLDER} with the value you gave; it has characters "
            "that can't be quoted safely there."
        )
    return f"Use this instead ({_SHELL_LABELS[shell]}):\n  {command}{note}"


def current_shell() -> Shell:
    """The shell this program was most likely started from."""
    if os.name != "nt":
        return "posix"
    import psutil

    try:
        names = [process.name().lower() for process in psutil.Process().parents()]
    except (psutil.Error, OSError):
        names = []
    for name in names:
        match name.removesuffix(".exe"):
            case "powershell" | "pwsh":
                return "powershell"
            case "cmd":
                return "cmd"
            case "bash" | "sh" | "zsh" | "fish":
                return "posix"
    return "powershell"


def _unquotable(arg: str, shell: Shell) -> bool:
    if shell == "cmd":
        return _CMD_UNQUOTABLE.search(arg) is not None
    return shell == "powershell" and _POWERSHELL_UNQUOTABLE.fullmatch(arg) is not None


def _shell_word(arg: str, shell: Shell) -> str:
    if _unquotable(arg, shell):
        option, separator, _ = arg.partition("=")
        if separator and re.fullmatch(r"--[\w-]+", option, re.ASCII):
            return f"{option}={_PLACEHOLDER}"
        return _PLACEHOLDER
    if shell == "posix":
        return arg if _POSIX_SAFE.fullmatch(arg) else shlex.quote(arg)
    if shell == "powershell":
        if _WINDOWS_SAFE.fullmatch(arg) and not _POWERSHELL_SPLITS.match(arg):
            return arg
        return f"'{arg.translate(_POWERSHELL_QUOTES)}'"
    if _WINDOWS_SAFE.fullmatch(arg):
        return arg
    # A final backslash would escape the closing quote.
    trailing = len(arg) - len(arg.rstrip("\\"))
    return f'"{arg}{chr(92) * trailing}"'
