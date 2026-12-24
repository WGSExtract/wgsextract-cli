"""Exercise the lifetime of the real exFAT test fixture."""

import shutil
import sys

import pytest

pytest_plugins = ["pytester"]


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("hdiutil") is None,
    reason="mounting an exFAT image without root needs macOS hdiutil",
)
def test_exfat_cases_share_the_mount_but_not_files(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\naddopts = --disable-plugin-autoload")
    pytester.makeconftest('pytest_plugins = ["tests.fat_volume"]')
    pytester.makepyfile(
        """
        def test_first_case(exfat_volume):
            (exfat_volume / "case.txt").touch()
            (exfat_volume.parent / "mounted.txt").touch()

        def test_next_case(exfat_volume):
            assert (exfat_volume.parent / "mounted.txt").is_file()
            assert not (exfat_volume / "case.txt").exists()
        """
    )
    result = pytester.runpytest_inprocess("-q")
    result.assert_outcomes(passed=2)
