import ctypes
import os
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests import htslib_helpers, sex_fixtures
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool, prepared_files, sparse_truncate
from tests.sex_fixtures import distributed_alignment, low_pass_alignment
from tests.test_bwa_mem2 import _prepared_genome
from tests.test_native_aligners import _copy_reference_index, _prepared_short_reads
from wgsextract_cli.core import bwa_mem2, dependencies, windows_arm64
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command


@needs_htslib
def test_761_cached_genomes_and_indexes_are_private_writable_copies(tmp_path):
    first = write_fasta(tmp_path / "first.fa", {"chr1": "ACGT"})
    second = write_fasta(tmp_path / "second.fa", {"chr1": "ACGT"})
    first.write_text("changed", encoding="utf-8")
    Path(str(first) + ".fai").unlink()
    assert second.read_text(encoding="utf-8") == ">chr1\nACGT\n"
    assert (
        run_command(
            ["samtools", "faidx", str(second), "chr1:2-3"], capture_output=True
        ).stdout
        == ">chr1:2-3\nCG\n"
    )
    changed = write_fasta(tmp_path / "changed.fa", {"chr1": "TGCA"})
    assert (
        run_command(
            ["samtools", "faidx", str(changed), "chr1:2-3"], capture_output=True
        ).stdout
        == ">chr1:2-3\nGC\n"
    )

    header = ["@SQ\tSN:chr1\tLN:4"]
    row = "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII"
    original = sam_to_bam([*header, row], tmp_path / "first.bam")
    copied = sam_to_bam([*header, row], tmp_path / "second.bam")
    Path(original).write_bytes(b"changed")
    Path(original + ".bai").unlink()
    assert (
        run_command(
            ["samtools", "view", copied, "chr1"], capture_output=True
        ).stdout.rstrip()
        == row
    )
    empty = sam_to_bam(header, tmp_path / "empty.bam")
    assert (
        run_command(
            ["samtools", "view", "-c", empty], capture_output=True
        ).stdout.strip()
        == "0"
    )


def test_761_large_metadata_files_do_not_allocate_gigabytes_on_windows(tmp_path):
    path = tmp_path / "large.bam"
    path.write_bytes(b"header")
    sparse_truncate(path, 8 * 1024**3)
    assert path.stat().st_size == 8 * 1024**3
    with path.open("rb") as stream:
        assert stream.read(6) == b"header"
        stream.seek(-4, os.SEEK_END)
        assert stream.read() == b"\0" * 4
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        size = kernel.GetCompressedFileSizeW
        size.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD))
        size.restype = wintypes.DWORD
        high = wintypes.DWORD()
        low = size(str(path), ctypes.byref(high))
        assert low != 0xFFFFFFFF or ctypes.get_last_error() == 0
        allocated = low + (high.value << 32)
    else:
        allocated = path.stat().st_blocks * 512
    assert allocated < 1024**2


def test_761_interrupted_fixture_repair_never_publishes_partial_inputs(tmp_path):
    interrupted = False

    def build(root: Path) -> None:
        (root / "left").write_bytes(b"partial" if interrupted else b"complete")
        if interrupted:
            raise OSError("builder interrupted")
        (root / "right").write_bytes(b"complete")

    args = (str(tmp_path).encode(), sys.executable, ("left", "right"), build)
    root = prepared_files(*args)
    (root / "left").unlink()
    interrupted = True
    with pytest.raises(OSError, match="interrupted"):
        prepared_files(*args)
    interrupted = False
    recovered = prepared_files(*args)
    assert (recovered / "left").read_bytes() == b"complete"
    assert (recovered / "right").read_bytes() == b"complete"


def test_prepared_files_recovers_from_leftover_staging_and_half_built_cache(tmp_path):
    interrupted = False

    def build(root: Path) -> None:
        # Mirror helpers like _genome/_short_reads that require a clean directory.
        ref_dir = root / "_build" / "ref"
        ref_dir.mkdir(parents=True)
        (ref_dir / "ref.fa").write_bytes(b">chr1\nACGT\n")
        if interrupted:
            raise OSError("builder interrupted")
        shutil.move(ref_dir / "ref.fa", root / "ref.fa")
        shutil.rmtree(root / "_build")

    args = (str(tmp_path).encode(), sys.executable, ("ref.fa",), build)
    root = prepared_files(*args)
    staging = root.with_name(f"{root.name}.staging")
    assert not staging.exists()

    # Simulate a half-built cache (no complete marker) plus a leftover staging
    # directory from a hard-killed build.
    shutil.rmtree(root)
    (root / "_build" / "ref").mkdir(parents=True)
    (root / "partial").write_bytes(b"half-built")
    (staging / "_build" / "ref").mkdir(parents=True)
    (staging / "stale").write_bytes(b"leftover")

    recovered = prepared_files(*args)
    assert recovered == root
    assert (recovered / "ref.fa").read_bytes() == b">chr1\nACGT\n"
    assert not staging.exists()
    assert not (recovered / "_build").exists()
    assert not (recovered / "partial").exists()
    assert not (recovered / "stale").exists()

    # A failed rebuild removes the half-built cache instead of publishing partial
    # output, and the subsequent retry succeeds cleanly.
    (root / "complete").unlink()
    interrupted = True
    with pytest.raises(OSError, match="interrupted"):
        prepared_files(*args)
    assert not root.exists()
    assert not staging.exists()
    interrupted = False
    rebuilt = prepared_files(*args)
    assert (rebuilt / "ref.fa").read_bytes() == b">chr1\nACGT\n"


def test_761_complete_fixtures_remain_readable_while_a_builder_holds_the_lock(
    tmp_path,
):
    def build(root: Path) -> None:
        (root / "input").write_bytes(b"complete")

    args = (str(tmp_path).encode(), sys.executable, ("input",), build)
    root = prepared_files(*args)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with build_lock(str(root) + ".lock"):
            result = pool.submit(prepared_files, *args).result(timeout=5)
            assert (result / "input").read_bytes() == b"complete"


@needs_htslib
def test_761_fixture_tools_accept_pixi_wrapper_commands(tmp_path, monkeypatch):
    pixi = shutil.which("pixi")
    if pixi is None:
        pytest.skip("Pixi needed to exercise a real tool launcher")
    args = [
        pixi,
        "run",
        "--no-install",
        "--manifest-path",
        str(Path(__file__).resolve().parents[1] / "pixi.toml"),
        "-e",
        "dev",
        "samtools",
    ]
    command = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
    # OS boundary: dependency discovery can return a launch command, not a file.
    monkeypatch.setattr(htslib_helpers, "get_tool_path", lambda _name: command)
    if windows_arm64.windows_native_machine() == windows_arm64.IMAGE_FILE_MACHINE_ARM64:
        with pytest.raises(WGSExtractError, match="cross-environment Pixi wrappers"):
            write_fasta(tmp_path / "wrapped.fa", {"chr1": "ACGT"})
        assert not (tmp_path / "wrapped.fa.fai").exists()
        return
    fasta = write_fasta(tmp_path / "wrapped.fa", {"chr1": "ACGT"})
    assert (
        run_command(
            [command, "faidx", str(fasta), "chr1:2-3"], capture_output=True
        ).stdout
        == ">chr1:2-3\nCG\n"
    )
    row = "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII"
    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:4", row], tmp_path / "wrapped.bam")
    assert (
        run_command([command, "view", bam, "chr1"], capture_output=True).stdout.rstrip()
        == row
    )


@needs_htslib
def test_2297_sex_fixtures_accept_wrapper_tool_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_samtools = get_tool_path("samtools")
    assert real_samtools is not None
    if cacheable_tool(real_samtools):
        wrapper_args = [
            sys.executable,
            "-c",
            "import subprocess, sys; raise SystemExit(subprocess.call(sys.argv[1:]))",
            real_samtools,
        ]
        command = (
            subprocess.list2cmdline(wrapper_args)
            if os.name == "nt"
            else shlex.join(wrapper_args)
        )
    else:
        command = real_samtools
    assert not cacheable_tool(command)
    # OS boundary: dependency discovery can return a launch command, not a file.
    monkeypatch.setattr(sex_fixtures, "get_tool_path", lambda _name: command)

    bam = distributed_alignment(
        tmp_path / "wrapped.bam", x_depth=1, y_depth=1, auto_depth=1
    )
    assert Path(bam).is_file() and Path(f"{bam}.bai").is_file()
    assert (
        int(
            run_command(
                [command, "view", "-c", bam], capture_output=True
            ).stdout.strip()
        )
        > 0
    )

    cram = low_pass_alignment(
        tmp_path / "wrapped.cram",
        x_spacing=10_000_000,
        y_spacing=10_000_000,
        auto_spacing=10_000_000,
        cram=True,
    )
    assert Path(cram).is_file() and Path(f"{cram}.crai").is_file()
    assert (
        int(
            run_command(
                [command, "view", "-c", cram], capture_output=True
            ).stdout.strip()
        )
        > 0
    )


def test_prepared_aligner_indexes_fall_back_to_wrapper_only_tools(
    tmp_path, monkeypatch
):
    wrapper = tmp_path / "wrapper.py"
    log = tmp_path / "invocations.log"
    wrapper.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "tool, subcommand, fasta = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        f"with Path({str(log)!r}).open('a', encoding='utf-8') as stream:\n"
        "    stream.write(f'{tool} {subcommand}\\n')\n"
        "suffixes = {\n"
        "    'samtools': ('.fai',),\n"
        f"    'bwa': {bwa_index.INDEX_SUFFIXES!r},\n"
        f"    'bwa-mem2': {bwa_mem2.INDEX_SUFFIXES!r},\n"
        "}[tool]\n"
        "for suffix in suffixes:\n"
        "    Path(f'{fasta}{suffix}').write_bytes(b'ok')\n",
        encoding="utf-8",
    )

    def wrapped_command(tool: str) -> str:
        args = [sys.executable, str(wrapper), tool]
        return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)

    wrapped_tools = {"samtools", "bwa", "bwa-mem2"}
    real_which = shutil.which
    real_get_tool_path = dependencies.get_tool_path

    def which_without_wrapped(cmd, mode=os.F_OK, path=None):
        if cmd in wrapped_tools:
            return None
        return real_which(cmd, mode=mode, path=path)

    def get_wrapped_tool_path(tool: str, *, fresh: bool = False) -> str | None:
        if tool in wrapped_tools:
            return wrapped_command(tool)
        return real_get_tool_path(tool, fresh=fresh)

    monkeypatch.setattr(shutil, "which", which_without_wrapped)
    monkeypatch.setattr(dependencies, "get_tool_path", get_wrapped_tool_path)
    monkeypatch.setattr(htslib_helpers, "get_tool_path", get_wrapped_tool_path)

    direct = tmp_path / "direct" / "ref.fa"
    direct.parent.mkdir()
    direct_content = b">chr1\nACGT\n"
    direct.write_bytes(direct_content)
    _copy_reference_index(direct, direct_content, "bwa", bwa_index.INDEX_SUFFIXES)
    _copy_reference_index(direct, direct_content, "bwa-mem2", bwa_mem2.INDEX_SUFFIXES)
    for suffix in (*bwa_index.INDEX_SUFFIXES, *bwa_mem2.INDEX_SUFFIXES):
        assert Path(f"{direct}{suffix}").is_file()

    short_reads = _prepared_short_reads(
        tmp_path / "short-reads",
        pairs=4,
        duplicates=1,
        index_bwa=True,
        index_mem2=True,
    )
    for suffix in (".fai", *bwa_index.INDEX_SUFFIXES, *bwa_mem2.INDEX_SUFFIXES):
        assert Path(f"{short_reads.ref}{suffix}").is_file()

    genome_dir = tmp_path / "bwa-mem2-genome"
    genome_dir.mkdir()
    genome_ref, r1, r2 = _prepared_genome(
        genome_dir,
        pairs=4,
        index_bwa=True,
        index_mem2=True,
    )
    assert Path(r1).is_file() and Path(r2).is_file()
    for suffix in (".fai", *bwa_index.INDEX_SUFFIXES, *bwa_mem2.INDEX_SUFFIXES):
        assert Path(f"{genome_ref}{suffix}").is_file()

    invocations = log.read_text(encoding="utf-8").splitlines()
    assert invocations.count("bwa index") == 3
    assert invocations.count("bwa-mem2 index") == 3
    assert invocations.count("samtools faidx") == 2
