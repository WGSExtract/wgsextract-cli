"""Linux-only checks for the native postprocess regression's RSS measurement."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from postprocess_memory import run_measured


@unittest.skipUnless(
    sys.platform == "linux", "wait4 peak RSS is measured in KiB on Linux"
)
class PostprocessMemoryMeasurementTest(unittest.TestCase):
    def test_peak_belongs_to_each_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            high = run_measured(
                [sys.executable, "-c", "data = bytearray(80 * 1024 * 1024)"],
                root / "high.log",
            )
            low = run_measured(
                [sys.executable, "-c", "print('child output')"], root / "low.log"
            )
            self.assertGreater(low, 0)
            self.assertLess(low * 2, high)
            self.assertEqual((root / "low.log").read_text(), "child output\n")

    def test_nonzero_exit_is_not_a_successful_measurement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                run_measured(
                    [sys.executable, "-c", "raise SystemExit(7)"],
                    Path(directory) / "failed.log",
                )
            self.assertEqual(caught.exception.returncode, 7)

    def test_signal_is_not_a_successful_measurement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                run_measured(
                    [
                        sys.executable,
                        "-c",
                        "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
                    ],
                    Path(directory) / "signal.log",
                )
            self.assertEqual(caught.exception.returncode, -15)


if __name__ == "__main__":
    unittest.main()
