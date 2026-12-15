"""Real htslib decoding for readers which ignore their supplied reference."""

from __future__ import annotations

import gzip
import os
import shlex
import shutil
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.htslib_helpers import needs_tools
from tests.http_server import serving
from wgsextract_cli.core.alignment.cram_reference import cram_reference_cache
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.utils import WGSExtractError, run_command

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _write_fasta_and_fai(path: Path, contigs: dict[str, str]) -> Path:
    fa_chunks: list[bytes] = []
    fai_lines: list[bytes] = []
    offset = 0
    for name, seq in contigs.items():
        header = f">{name}\n".encode("ascii")
        fa_chunks.append(header)
        offset += len(header)
        seq_bytes = seq.encode("ascii")
        line_bases = len(seq_bytes)
        body = seq_bytes + b"\n"
        fa_chunks.append(body)
        fai_lines.append(
            f"{name}\t{line_bases}\t{offset}\t{line_bases}\t{line_bases + 1}\n".encode(
                "ascii"
            )
        )
        offset += len(body)
    path.write_bytes(b"".join(fa_chunks))
    Path(f"{path}.fai").write_bytes(b"".join(fai_lines))
    return path


def _write_cram(lines: Sequence[str], cram_path: Path, reference: Path) -> str:
    pysam = _get_pysam()
    if pysam is None:
        sam_path = cram_path.with_suffix(".unsorted.sam")
        sam_lines = [
            "@HD\tVN:1.6\tSO:unsorted",
            *(line for line in lines if not line.startswith("@HD\t")),
        ]
        sam_path.write_bytes(("\n".join(sam_lines) + "\n").encode("utf-8"))
        run_command(
            [
                "samtools",
                "sort",
                "-O",
                "cram",
                "--reference",
                str(reference),
                "-o",
                str(cram_path),
                str(sam_path),
            ]
        )
        return str(cram_path)

    sq: list[dict[str, object]] = []
    records_text: list[str] = []
    for line in lines:
        if line.startswith("@SQ\t"):
            fields = dict(part.split(":", 1) for part in line.split("\t")[1:])
            sq.append({"SN": fields["SN"], "LN": int(fields["LN"])})
        elif not line.startswith("@"):
            records_text.append(line)
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            header = pysam.AlignmentHeader.from_dict(
                {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": sq}
            )
            records = [
                pysam.AlignedSegment.fromstring(line, header) for line in records_text
            ]
            records.sort(
                key=lambda r: (
                    r.reference_id if r.reference_id >= 0 else 1_000_000,
                    r.reference_start,
                )
            )
            with pysam.AlignmentFile(
                str(cram_path), "wc", header=header, reference_filename=str(reference)
            ) as out:
                for rec in records:
                    out.write(rec)
        finally:
            pysam.set_verbosity(prev)
    return str(cram_path)


@needs_tools("samtools")
@pytest.mark.parametrize(
    "suffix", ["", ".gz", ".bgz"], ids=["plain", "gzip", "bgzf-name"]
)
def test_1061_missing_ur_decodes_from_local_reference(tmp_path, monkeypatch, suffix):
    encoding = _write_fasta_and_fai(
        tmp_path / "gone.fa", {"chr1": "aCgT" * 1000, "chr2": "TGCA" * 1000}
    )
    reference = tmp_path / "reference.fa"
    shutil.copyfile(encoding, reference)
    shutil.copyfile(str(encoding) + ".fai", str(reference) + ".fai")
    cram = _write_cram(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:4000",
            "@SQ\tSN:chr2\tLN:4000",
            f"one\t0\tchr1\t101\t60\t100M\t*\t0\t0\t{'ACGT' * 25}\t{'I' * 100}",
            f"two\t0\tchr2\t101\t60\t100M\t*\t0\t0\t{'TGCA' * 25}\t{'I' * 100}",
        ],
        tmp_path / "reads.cram",
        encoding,
    )
    for path in tmp_path.glob("gone.fa*"):
        path.unlink()
    if suffix:
        Path(str(reference) + suffix).write_bytes(
            gzip.compress(reference.read_bytes(), compresslevel=1)
        )
        shutil.copyfile(str(reference) + ".fai", str(reference) + suffix + ".fai")
        reference = reference.with_name(reference.name + suffix)
    monkeypatch.setenv("REF_PATH", str(tmp_path / "missing"))
    monkeypatch.setenv("REF_CACHE", str(tmp_path / "missing-cache"))
    before = (os.environ["REF_PATH"], os.environ["REF_CACHE"])
    work = tmp_path / (
        "cache:100%s with spaces" if os.name != "nt" else "cache with spaces"
    )
    work.mkdir()
    with cram_reference_cache(cram, str(reference), work) as cache:
        # No -T: this is the reader behaviour that broke native DeepVariant.
        result = run_command(
            ["samtools", "view", cram],
            capture_output=True,
            env={**os.environ, "REF_PATH": f"{cache.name}/%s", "REF_CACHE": ""},
            cwd=work,
        )
        rows = [line.split("\t") for line in result.stdout.splitlines()]
        assert [(row[0], row[9]) for row in rows] == [
            ("one", "ACGT" * 25),
            ("two", "TGCA" * 25),
        ]
    assert list(work.iterdir()) == []
    assert (os.environ["REF_PATH"], os.environ["REF_CACHE"]) == before
    wrong = _write_fasta_and_fai(
        tmp_path / "wrong.fa", {"chr1": "TGCA" * 1000, "chr2": "ACGT" * 1000}
    )
    with (
        pytest.raises(WGSExtractError, match="M5"),
        cram_reference_cache(cram, str(wrong), work),
    ):
        pytest.fail("A mismatched reference must not reach the native reader")
    assert list(work.iterdir()) == []


@pytest.mark.parametrize(
    ("mode", "confirm_bulk", "remote_input", "allowed"),
    [
        ("off", True, True, False),
        ("full", False, False, False),
        ("low", True, False, False),
        ("low", False, True, False),
        ("low", True, True, True),
    ],
)
def test_1591_legacy_native_url_fallback_obeys_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    confirm_bulk: bool,
    remote_input: bool,
    allowed: bool,
) -> None:
    require_bare_name_fakes()
    curl = shutil.which("curl")
    if not curl:
        pytest.skip("curl unavailable for legacy HTSlib transport probe")
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setenv("NO_PROXY", "*")
    with serving(data=b"reference") as http:
        # Older HTSlib uses libcurl to follow the CRAM header's reference URL.
        command = [curl, "-fsS", "--max-time", "5"]
        fallback = http.url_for("reference.fa")
        http.files["reads.cram"] = b"remote reads"
        if os.name == "nt":
            python_tool(
                tmp_path,
                "samtools",
                "import subprocess, sys\n"
                f"url = sys.argv[-1] if sys.argv[-1].startswith('http://') else {fallback!r}\n"
                f"raise SystemExit(subprocess.call({command!r} + [url]))",
            )
        else:
            fake = tmp_path / "samtools"
            fake.write_bytes(
                (
                    "#!/bin/sh\n"
                    'last=""\n'
                    'for arg in "$@"; do last="$arg"; done\n'
                    'case "$last" in\n'
                    '  http://*) url="$last" ;;\n'
                    f"  *) url={shlex.quote(fallback)} ;;\n"
                    "esac\n"
                    f'exec {shlex.quote(curl)} -fsS --max-time 5 "$url"\n'
                ).encode()
            )
            fake.chmod(0o755)
        reads = http.url_for("reads.cram") if remote_input else "reads.cram"
        with network_options(mode, confirm_bulk):
            run = run_command(["samtools", "view", reads], True, check=False)
        if allowed:
            assert run.stdout == "remote reads"
            assert http.get_paths == ["reads.cram"]
        else:
            assert run.returncode != 0
            assert not http.requests
