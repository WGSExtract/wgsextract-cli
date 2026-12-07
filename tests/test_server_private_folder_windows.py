"""Regressions for #2252: the Windows owner-only quarantine DACL check."""

from __future__ import annotations

import pytest

from wgsextract_cli.server._private_folder_windows import classify_windows_folder

USER = "S-1-5-21-1-2-3-1001"
EXPECTED = f"O:{USER}D:P(A;OICI;FA;;;{USER})"


@pytest.mark.parametrize(
    ("actual", "access"),
    [
        (EXPECTED, "private"),
        (f"O:{USER}D:PAI(A;OICI;FA;;;{USER})", "private"),
        (f"O:BAD:P(A;OICI;FA;;;{USER})", "foreign"),
        (f"D:P(A;OICI;FA;;;{USER})", "foreign"),
        (f"O:{USER}D:AI(A;OICI;FA;;;{USER})(A;OICIID;FA;;;BU)", "shared"),
        (f"O:{USER}D:P(A;OICI;FA;;;{USER})(A;OICI;0x1301bf;;;AU)", "shared"),
        (f"O:{USER}D:P(A;OICI;FA;;;BU)", "shared"),
        (f"O:{USER}D:NO_ACCESS_CONTROL", "shared"),
        (f"O:{USER}", "shared"),
    ],
    ids=[
        "owner-only",
        "owner-only-auto-inherited",
        "administrators-own-it",
        "no-owner",
        "inherits-from-output-folder",
        "extra-entry",
        "grants-other-users",
        "null-dacl",
        "no-dacl",
    ],
)
def test_2252_windows_folder_is_private_only_with_the_owner_only_dacl(
    actual: str, access: str
) -> None:
    assert classify_windows_folder(actual, EXPECTED) == access
