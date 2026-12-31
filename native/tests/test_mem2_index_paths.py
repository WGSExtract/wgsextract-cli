"""Qualify macOS MEM2 path boundaries without sharing failed-probe directories."""

import argparse
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packaging/windows"))
from native_paths import exercise, folder_of_length, record_lines  # noqa: E402

SUFFIXES = (".0123", ".ann", ".amb", ".bwt.2bit.64", ".pac")
LONGEST = ".bwt.2bit.64"


class Mem2IndexPaths(unittest.TestCase):
    executable: Path
    root: Path

    @classmethod
    def setUpClass(cls):
        cls.limit = os.pathconf(cls.root, "PC_PATH_MAX") - 1
        cls.baseline = cls.root / "baseline"
        cwd = cls.root / "baseline-cwd"
        cwd.mkdir()
        cls.expected = exercise(cls.executable, cls.baseline, cwd=cwd)
        (cls.root / "baseline.bin").write_bytes(cls.expected)
        if list(cwd.iterdir()):
            raise AssertionError("Baseline left stray working-directory files")
        # exercise() leaves .alt enabled; the default-only control must not use it.
        Path(str(cls.baseline / "reference.fa") + ".alt").unlink()
        cls.sam = record_lines(
            subprocess.check_output(
                [
                    cls.executable,
                    "mem",
                    "-t",
                    "1",
                    cls.baseline / "reference.fa",
                    cls.baseline / "reads.fq",
                ],
                cwd=cwd,
                timeout=60,
            )
        )
        (cls.root / "baseline.sam").write_bytes(cls.sam)

    def setUp(self):
        self.case = self.root / self._testMethodName
        self.case.mkdir()
        self.cwd = self.case / "cwd"
        self.cwd.mkdir()

    def command(self, *args):
        result = subprocess.run(
            [self.executable, *map(str, args)],
            cwd=self.cwd,
            capture_output=True,
            timeout=60,
            check=False,
        )
        (self.case / "stdout").write_bytes(result.stdout)
        (self.case / "stderr").write_bytes(result.stderr)
        return result

    def boundary(self, name, suffix, *, excess=0):
        folder = folder_of_length(
            self.case / "data", self.limit - len("/" + name + suffix) + excess
        )
        folder.mkdir(parents=True)
        prefix = folder / name
        sidecar = Path(str(prefix) + suffix)
        # Control the actual absolute pathname string, not just its length.
        if excess > 0:
            with self.assertRaises(OSError) as caught:
                sidecar.write_bytes(b"control")
            self.assertEqual(caught.exception.errno, errno.ENAMETOOLONG)
        else:
            sidecar.write_bytes(b"control")
            sidecar.unlink()
        return prefix

    def reference(self, path=None):
        path = path or self.case / "reference.fa"
        shutil.copyfile(self.baseline / "reference.fa", path)
        return path

    def refuse(self, *args, intended, planted=()):
        before = {p: p.read_bytes() for p in planted}
        result = self.command(*args)
        self.assertEqual(result.returncode, 1, result.stderr.decode(errors="replace"))
        self.assertIn(os.fsencode(intended), result.stderr)
        self.assertEqual(set(self.cwd.iterdir()), set(planted))
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        # Shorter intended sidecars may remain, but no truncated names elsewhere.
        allowed = {"reference.fa", "custom-prefix", "stdout", "stderr", "cwd", "data"}
        for path in self.case.rglob("*"):
            if path.is_file() and path.parent != self.cwd:
                self.assertTrue(
                    path.name in allowed
                    or path.name
                    in {
                        prefix + suffix
                        for prefix in ("reference.fa", "custom-prefix")
                        for suffix in SUFFIXES
                    },
                    str(path),
                )

    def test_3248_supported_paths(self):
        combined = self.limit - len("/custom-prefix" + LONGEST)
        paths = [self.case / "accent-é", self.case / "日本_данные"]
        paths += [
            folder_of_length(self.case / "long", n)
            for n in (301, 1101, combined)
            if n <= combined
        ]
        for number, path in enumerate(paths):
            with self.subTest(path_bytes=len(os.fsencode(path))):
                cwd = self.case / f"cwd-{number}"
                cwd.mkdir()
                self.assertEqual(
                    exercise(self.executable, path, cwd=cwd), self.expected
                )
                self.assertEqual(list(cwd.iterdir()), [])

    def test_3248_default_last_valid(self):
        reference = self.reference(self.boundary("reference.fa", LONGEST))
        result = self.command("index", reference)
        self.assertEqual(result.returncode, 0, result.stderr)
        for suffix in SUFFIXES:
            self.assertEqual(
                Path(str(reference) + suffix).read_bytes(),
                Path(str(self.baseline / "reference.fa") + suffix).read_bytes(),
            )
        result = self.command("mem", "-t", "1", reference, self.baseline / "reads.fq")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(record_lines(result.stdout), self.sam)
        self.assertEqual(list(self.cwd.iterdir()), [])

    def test_3248_default_suffix_over_limit(self):
        reference = self.reference(self.boundary("reference.fa", LONGEST, excess=1))
        self.refuse("index", reference, intended=str(reference) + LONGEST)

    def test_3248_custom_suffix_over_limit(self):
        prefix = self.boundary("custom-prefix", LONGEST, excess=1)
        self.refuse(
            "index", "-p", prefix, self.reference(), intended=str(prefix) + LONGEST
        )

    def test_3248_load_suffix_over_limit(self):
        reference = self.reference(self.boundary("reference.fa", LONGEST, excess=1))
        for suffix in SUFFIXES:
            if suffix != LONGEST:
                shutil.copyfile(
                    Path(str(self.baseline / "reference.fa") + suffix),
                    Path(str(reference) + suffix),
                )
        self.refuse(
            "mem",
            "-t",
            "1",
            reference,
            self.baseline / "reads.fq",
            intended=str(reference) + LONGEST,
        )

    def test_3248_reference_at_limit(self):
        reference = self.reference(self.boundary("reference.fa", ""))
        self.refuse("index", reference, intended=str(reference) + ".pac")

    def over_limit_prefix(self):
        prefix = folder_of_length(self.case / "data", self.limit + 30)
        with self.assertRaises(OSError) as caught:
            Path(str(prefix) + LONGEST).write_bytes(b"control")
        self.assertEqual(caught.exception.errno, errno.ENAMETOOLONG)
        return prefix

    def test_3248_prefix_over_limit(self):
        prefix = self.over_limit_prefix()
        self.refuse(
            "index", "-p", prefix, self.reference(), intended=str(prefix) + ".pac"
        )

    def test_3248_load_prefix_over_limit(self):
        prefix = self.over_limit_prefix()
        self.refuse(
            "mem",
            "-t",
            "1",
            prefix,
            self.baseline / "reads.fq",
            intended=str(prefix) + LONGEST,
        )

    def test_3248_load_prefix_ignores_planted_index(self):
        planted = []
        for suffix in SUFFIXES:
            destination = self.cwd / suffix
            shutil.copyfile(
                Path(str(self.baseline / "reference.fa") + suffix), destination
            )
            planted.append(destination)
        prefix = self.over_limit_prefix()
        self.refuse(
            "mem",
            "-t",
            "1",
            prefix,
            self.baseline / "reads.fq",
            intended=str(prefix) + LONGEST,
            planted=planted,
        )

    def blocked_writer(self, suffix):
        reference = self.reference()
        blocked = Path(str(reference) + suffix)
        blocked.mkdir()
        self.refuse("index", reference, intended=blocked)
        self.assertTrue(blocked.is_dir())

    def test_3248_0123_writer_open_failure(self):
        self.blocked_writer(".0123")

    def test_3248_checkpoint_writer_open_failure(self):
        self.blocked_writer(LONGEST)


def qualify(executable: Path, root: Path) -> dict[str, object]:
    Mem2IndexPaths.executable = executable
    Mem2IndexPaths.root = root
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Mem2IndexPaths)
    )
    if not result.wasSuccessful():
        raise AssertionError("MEM2 index path qualification failed")
    return {
        "tool": executable.name,
        "path_limit": Mem2IndexPaths.limit,
        "runtime": "passed: MEM2 supported paths, isolated refusals and blocked writers",
        "baseline_sha256": hashlib.sha256(Mem2IndexPaths.expected).hexdigest(),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True)
    print(
        json.dumps(
            qualify(args.executable.resolve(strict=True), args.directory.resolve())
        )
    )
