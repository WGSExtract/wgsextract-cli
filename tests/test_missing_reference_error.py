"""Missing-reference install hints retain the library on POSIX and Windows."""

import re
import shlex

import pytest

from tests.cli_helpers import parse_wgsextract
from wgsextract_cli.core import runtime
from wgsextract_cli.core.ref_library.needs import missing_reference_error
from wgsextract_cli.core.results import CommandResult, fail_from_exception
from wgsextract_cli.core.tool_commands import _windows_command_line_split

_GRCH37_HEADER = "@SQ\tSN:1\tLN:249250621\n"
_HS37D5_HEADER = _GRCH37_HEADER + "".join(
    f"@SQ\tSN:c{i}\tLN:{1000 + i}\n" for i in range(85)
)


@pytest.mark.parametrize(
    "header,reference_name,code",
    [
        (_HS37D5_HEADER, "hs37d5", "hs37d5"),
        (_GRCH37_HEADER, "GRCh37", "<CODE>"),
        ("", None, "<CODE>"),
    ],
    ids=["catalogued", "uncatalogued", "unknown"],
)
@pytest.mark.parametrize(
    "windows,destination",
    [
        (False, "/reference library's folder"),
        (True, r"C:\Reference Library"),
        (True, "C:\\Reference Library\\"),
    ],
    ids=["posix", "windows", "windows-trailing-backslash"],
)
def test_missing_reference_error_install_hint_preserves_library(
    monkeypatch, header, reference_name, code, windows, destination
):
    monkeypatch.setattr(runtime, "is_windows_host", lambda: windows)
    error = missing_reference_error(
        "variant calling", header=header, signature="unmatched", ref=destination
    )
    message = str(error)
    if reference_name is not None:
        assert reference_name in message
    match = re.search(r"`(wgsextract ref get .*?)`, or pass", message)
    assert match is not None, message
    split = _windows_command_line_split if windows else shlex.split
    if code == "<CODE>":
        listing = re.search(r"`(wgsextract ref list .*?)`, install", message)
        assert listing is not None, message
        program, *listed = split(listing.group(1))
        assert program == "wgsextract"
        assert listed == ["ref", "list", "--ref", destination]
    program, *words = split(match.group(1))
    assert program == "wgsextract"
    assert words == ["ref", "get", code, "--ref", destination]
    # A fallback's placeholder must be replaced with a catalog code by the user.
    words[2] = "hs37d5"
    args, _ = parse_wgsextract("ref", *words[1:])
    assert args._command == "ref get"
    assert args.ref == destination

    result = CommandResult("call small")
    fail_from_exception(result, error)
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "reference_missing"


@pytest.mark.parametrize("ref", [None, "/reference library/genome.fa"])
def test_missing_reference_error_install_hint_does_not_use_fasta_as_library(ref):
    error = missing_reference_error(
        "variant calling", header=_HS37D5_HEADER, signature="unmatched", ref=ref
    )
    assert "`wgsextract ref get hs37d5`" in str(error)
