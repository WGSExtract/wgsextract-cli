import contextlib
import errno
import json
import logging
import multiprocessing
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.htslib_helpers import bgzip_index, needs_htslib, needs_tools, sam_to_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import config
from wgsextract_cli.core.alignment import bwa_index as bwa_index
from wgsextract_cli.core.atomic_output import (
    atomic_output,
    publication_lock,
    publish_output_set,
)
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.file_lock import LockTimeoutError, build_lock, exclusive_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.mark.skipif(
    not shutil.which("setfacl"), reason="needs POSIX ACL tools (setfacl)"
)
def test_2009_inherited_acl_cannot_widen_who_reads_a_genomic_copy(
    tmp_path: Path,
) -> None:
    # #2009 review: chmod only sets an ACL's mask, so a folder's default ACL
    # could let a user read the copy who cannot read the source.
    from wgsextract_cli.core.sidecar_permissions import apply_source_read_mode

    folder = tmp_path / "shared"
    folder.mkdir()
    try:
        subprocess.run(
            ["setfacl", "-d", "-m", "u:nobody:r", folder],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        pytest.skip("this filesystem doesn't support POSIX ACLs")
    source = tmp_path / "calls.vcf"
    source.write_text("source", encoding="utf-8")
    source.chmod(0o640)
    copy = folder / "calls.vcf.gz"
    copy.write_text("copy", encoding="utf-8")
    apply_source_read_mode(copy, source)
    acl = subprocess.run(
        ["getfacl", "-c", "-e", copy], check=True, capture_output=True, text=True
    ).stdout
    nobody = next(line for line in acl.splitlines() if line.startswith("user:nobody:"))
    assert "#effective:---" in nobody, acl


_REPO_ROOT = str(Path(__file__).resolve().parents[1])

_RUN_1993_CLI_BATCH = """\
import stat
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from tests.fakes.in_process_cli import run_cli_in_process

plain, copy, tabix, large, bam, cram, fasta, reference = (
    Path(p) for p in sys.argv[2:10]
)
expected = int(sys.argv[10])


def run_step(argv: list[str]) -> None:
    rc, _, stderr = run_cli_in_process(argv)
    if rc != 0:
        raise SystemExit(f"{argv!r} failed (exit {rc}): {stderr}")


run_step(["vcf", "compress", "--input", str(plain), "--new-copy"])
actual_tabix = stat.S_IMODE(tabix.stat().st_mode)
if actual_tabix != expected:
    raise SystemExit(f"tabix mode {oct(actual_tabix)} != {oct(expected)}")
tabix.unlink()
for argv in (
    ["vcf", "index", "--input", str(copy)],
    ["vcf", "index", "--input", str(large)],
    ["reads", "index", "--input", str(bam)],
    ["reads", "index", "--input", str(cram)],
):
    run_step(argv)
fasta.unlink()
run_step(["ref", "check", "--ref", str(reference)])
"""


def _permission_vcf_text(length: int, pos: int) -> str:
    return (
        f"##fileformat=VCFv4.2\n##contig=<ID=1,length={length}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"1\t{pos}\t.\tA\tG\t.\tPASS\t.\n"
    )


@pytest.fixture(scope="module")
def _permission_source_templates(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("perm-1993-templates")
    plain_large = root / "large-position.vcf"
    plain_large.write_text(
        _permission_vcf_text(600_000_000, 550_000_000), encoding="utf-8"
    )
    run_command(["bgzip", plain_large])
    bam = root / "reads.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:1\tLN:1000",
            "read\t0\t1\t10\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        bam,
    )
    fasta = root / "ref.fa"
    fasta.write_bytes(b">1\n" + b"A" * 1000 + b"\n")
    fasta_for_gz = root / "ref-gz.fa"
    shutil.copy2(fasta, fasta_for_gz)
    run_command(["bgzip", fasta_for_gz])
    ref_gz = root / "ref.fa.gz"
    Path(f"{fasta_for_gz}.gz").rename(ref_gz)
    return {
        "large_vcf_gz": root / "large-position.vcf.gz",
        "bam": bam,
        "bai": Path(f"{bam}.bai"),
        "fasta": fasta,
        "ref_gz": ref_gz,
    }


@needs_htslib
@pytest.mark.skipif(os.name == "nt", reason="POSIX read permissions and umask")
@pytest.mark.parametrize(
    "source_mode,mask,expected",
    [
        (0o644, 0o022, 0o644),
        (0o644, 0o002, 0o644),
        (0o644, 0o077, 0o600),
        (0o640, 0o022, 0o640),
    ],
)
def test_1993_new_indexes_and_bgzf_copies_keep_source_read_permissions(
    tmp_path: Path,
    _permission_source_templates: dict[str, Path],
    source_mode: int,
    mask: int,
    expected: int,
) -> None:
    plain = tmp_path / "calls.vcf"
    plain.write_text(_permission_vcf_text(1_000, 2), encoding="utf-8")
    plain.chmod(source_mode)
    copy = tmp_path / "calls.vcf.gz"
    tabix = tmp_path / "calls.vcf.gz.tbi"

    large = tmp_path / "large-position.vcf.gz"
    shutil.copy2(_permission_source_templates["large_vcf_gz"], large)
    large.chmod(source_mode)

    bam = tmp_path / "reads.bam"
    shutil.copy2(_permission_source_templates["bam"], bam)
    bam_bai = Path(f"{bam}.bai")
    shutil.copy2(_permission_source_templates["bai"], bam_bai)
    bam_bai.unlink()
    bam.chmod(source_mode)

    fasta = tmp_path / "ref.fa"
    shutil.copy2(_permission_source_templates["fasta"], fasta)
    cram = tmp_path / "reads.cram"
    run_command(["samtools", "view", "-C", "-T", fasta, "-o", cram, bam])
    cram.chmod(source_mode)

    reference = tmp_path / "ref.fa.gz"
    shutil.copy2(_permission_source_templates["ref_gz"], reference)
    reference.chmod(source_mode)

    # Run all six CLI invocations in one child process under the requested umask
    # via run_cli_in_process so each step has isolated CLI state under the real
    # POSIX umask without paying 6x interpreter startup.
    subprocess.run(
        [
            sys.executable,
            "-c",
            _RUN_1993_CLI_BATCH,
            _REPO_ROOT,
            str(plain),
            str(copy),
            str(tabix),
            str(large),
            str(bam),
            str(cram),
            str(fasta),
            str(reference),
            str(expected),
        ],
        check=True,
        umask=mask,
    )
    for artifact in (
        copy,
        tabix,
        tmp_path / "large-position.vcf.gz.csi",
        tmp_path / "reads.bam.bai",
        tmp_path / "reads.cram.crai",
        tmp_path / "ref.fa.gz.fai",
        tmp_path / "ref.fa.gz.gzi",
    ):
        assert stat.S_IMODE(artifact.stat().st_mode) == expected, artifact.name


def test_atomic_writer_failure_keeps_previous_output_and_index(tmp_path):
    output = tmp_path / "calls.vcf.gz"
    index = Path(str(output) + ".tbi")
    output.write_bytes(b"valid previous output")
    index.write_bytes(b"previous index")
    with pytest.raises(RuntimeError), atomic_output(output) as staged:
        Path(staged).write_bytes(b"interrupted output")
        raise RuntimeError("interrupted")
    assert output.read_bytes() == b"valid previous output"
    assert index.read_bytes() == b"previous index"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "calls.vcf.gz",
        "calls.vcf.gz.tbi",
    ]
    with atomic_output(output) as staged:
        Path(staged).write_bytes(b"completed output")
    assert output.read_bytes() == b"completed output"
    assert not index.exists()


def test_atomic_mode_still_cleans_partial_outputs_from_direct_writers(tmp_path):
    from wgsextract_cli.commands._extract_helpers import cleanup_files
    from wgsextract_cli.core.atomic_output import atomic_output_mode

    output = tmp_path / "partial.bam"
    temporary = tmp_path / "spill.bam"
    with (
        atomic_output_mode(True),
        pytest.raises(RuntimeError),
        cleanup_files(temp=[temporary], on_failure=[output]),
    ):
        output.write_bytes(b"partial direct output")
        temporary.write_bytes(b"spill")
        raise RuntimeError("writer interrupted")
    assert not output.exists() and not temporary.exists()


@needs_tools("samtools", "bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("command", ["to-ubam", "table"])
def test_alternative_input_does_not_validate_unmounted_configured_bam(
    tmp_path, command
):
    config_file = tmp_path / "config.toml"
    unmounted = (tmp_path / "unmounted" / "default.bam").as_posix()
    config_file.write_text(f'input_path = "{unmounted}"\n', encoding="utf-8")
    outdir = tmp_path / "out"
    if command == "to-ubam":
        reads = tmp_path / "reads.fq"
        reads.write_text("@r1\nACGTACGT\n+\nIIIIIIII\n", encoding="utf-8")
        argv = ["reads", "convert", "--to", "ubam", "--r1", str(reads), "--sample", "S"]
    else:
        vcf = tmp_path / "calls.vcf"
        vcf.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t5\t.\tA\tG\t50\tPASS\t.\n",
            encoding="utf-8",
        )
        argv = ["vcf", "export", "--vcf-input", bgzip_index(vcf)]
    main([*argv, "--outdir", str(outdir), "--config", str(config_file)])
    assert any(outdir.iterdir())


def test_publication_failure_restores_the_previous_index(tmp_path, monkeypatch):
    output = tmp_path / "alignment.bam"
    index = Path(str(output) + ".bai")
    output.write_bytes(b"previous BAM")
    index.write_bytes(b"previous index")
    alternate = output.with_suffix(".bai")
    alternate.write_bytes(b"alternate index")
    replace = os.replace

    def fail_output_publication(source, target):
        if Path(target) == output:
            raise PermissionError("output is busy")
        replace(source, target)

    monkeypatch.setattr(os, "replace", fail_output_publication)
    with pytest.raises(PermissionError), atomic_output(output) as staged:
        Path(staged).write_bytes(b"new BAM")
        Path(staged + ".bai").write_bytes(b"new index")
        Path(staged + ".csi").write_bytes(b"new CSI index")
    assert output.read_bytes() == b"previous BAM"
    assert index.read_bytes() == b"previous index"
    assert alternate.read_bytes() == b"alternate index"
    assert set(tmp_path.iterdir()) == {output, index, alternate}


@pytest.mark.parametrize("previous", [b'{"previous": true}', None])
def test_2424_rollback_removes_a_published_manifest_whose_staged_name_was_taken(
    tmp_path, previous
):
    work = tmp_path / "work"
    work.mkdir()
    sidecar = work / "big.bin.download.json"
    staged = tmp_path / "big.bin.partial"
    manifest = tmp_path / "big.bin.download.json"
    dest = tmp_path / "big.bin"
    sidecar.write_bytes(b'{"new": true}')
    staged.write_bytes(b"download")
    if previous is not None:
        manifest.write_bytes(previous)

    def reject():
        # Another writer recreates the staged manifest name as a dangling link.
        try:
            sidecar.symlink_to(work / "missing")
        except OSError:
            pytest.skip("symlinks are unavailable")
        raise WGSExtractError("download rejected")

    with pytest.raises(WGSExtractError, match="download rejected"):
        publish_output_set(
            {sidecar: manifest, staged: dest},
            finalize=reject,
            allow_empty=True,
            retain_staged_on_error=True,
        )

    if previous is None:
        assert not os.path.lexists(manifest)
    else:
        assert manifest.read_bytes() == previous
    assert sidecar.is_symlink() and not sidecar.exists()
    assert staged.read_bytes() == b"download" and not dest.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@pytest.mark.parametrize("suffix", [".csi", ".tbi"])
def test_new_variant_index_inherits_restricted_output_mode(tmp_path, suffix):
    final = tmp_path / "calls.vcf.gz"
    final.write_bytes(b"original")
    final.chmod(0o600)
    index = Path(f"{final}{suffix}")
    staged = tmp_path / "updated.vcf.gz"
    staged.write_bytes(b"updated")
    staged_index = Path(f"{staged}{suffix}")
    staged_index.write_bytes(b"index")
    staged_index.chmod(0o644)

    publish_output_set({staged_index: index, staged: final})

    assert stat.S_IMODE(index.stat().st_mode) == 0o600


def test_atomic_output_publishes_the_index_its_writer_wrote(tmp_path):
    """#545: samtools --write-index indexes the staged file as it writes it."""
    output = tmp_path / "alignment.bam"
    index = Path(str(output) + ".bai")
    output.write_bytes(b"previous BAM")
    index.write_bytes(b"previous index")
    with atomic_output(output) as staged:
        Path(staged).write_bytes(b"new BAM")
        Path(staged + ".bai").write_bytes(b"new index")
    assert output.read_bytes() == b"new BAM"
    assert index.read_bytes() == b"new index"
    assert set(tmp_path.iterdir()) == {output, index}


@pytest.mark.parametrize("staged_without_links", [False, True])
def test_failed_index_publication_restores_the_previous_pair(
    tmp_path, monkeypatch, staged_without_links
):
    """#545 review: the data and its index are published or restored together."""
    output = tmp_path / "alignment.bam"
    index = Path(str(output) + ".bai")
    output.write_bytes(b"previous BAM")
    index.write_bytes(b"previous index")
    real_replace = os.replace

    def failing_index_rename(src, dst):
        if str(src).endswith(".partial.bam.bai"):
            raise OSError("disk went away")
        real_replace(src, dst)

    def refused_link(src, dst):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    if staged_without_links:
        monkeypatch.setattr(os, "link", refused_link)
    monkeypatch.setattr(os, "replace", failing_index_rename)
    with (
        pytest.raises(OSError, match="disk went away"),
        atomic_output(
            output, staging_directory=tmp_path if staged_without_links else None
        ) as staged,
    ):
        Path(staged).write_bytes(b"new BAM")
        Path(staged + ".bai").write_bytes(b"new index")
    assert output.read_bytes() == b"previous BAM"
    assert index.read_bytes() == b"previous index"
    assert set(tmp_path.iterdir()) == {output, index}


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only replacement refusal")
def test_3281_atomic_write_cleans_up_after_read_only_refusal(tmp_path: Path) -> None:
    from wgsextract_cli.core._atomic_write import atomic_write

    target = tmp_path / "config.toml"
    target.write_bytes(b"original")
    target.chmod(stat.S_IREAD)
    attributes = target.stat().st_file_attributes
    try:
        with pytest.raises(PermissionError) as refused:
            atomic_write(target, b"updated")
        assert target.read_bytes() == b"original"
        assert target.stat().st_file_attributes == attributes
        assert list(tmp_path.iterdir()) == [target]
        assert refused.value.filename2 == str(target)
    finally:
        target.chmod(stat.S_IWRITE)


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing rules")
def test_3281_atomic_write_keeps_replace_error_if_cleanup_fails(tmp_path: Path) -> None:
    from wgsextract_cli.core._atomic_write import atomic_write

    target = tmp_path / "config.toml"
    target.write_bytes(b"original")
    with contextlib.ExitStack() as readers:

        def hold_partial() -> None:
            (partial,) = tmp_path.glob(".config.*.partial.toml")
            readers.enter_context(partial.open("rb"))

        with pytest.raises(PermissionError) as refused:
            atomic_write(target, b"updated", before_replace=hold_partial)
        assert refused.value.filename2 == str(target)
        assert target.read_bytes() == b"original"


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing rules")
def test_3281_atomic_write_cleans_up_with_delete_sharing_reader(tmp_path: Path) -> None:
    import _winapi

    from wgsextract_cli.core._atomic_write import atomic_write

    with contextlib.ExitStack() as readers:

        def abort() -> None:
            (partial,) = tmp_path.glob(".config.*.partial.toml")
            # GENERIC_READ, share read/write/delete, OPEN_EXISTING.
            handle = _winapi.CreateFile(str(partial), 0x80000000, 7, 0, 3, 0, 0)
            readers.callback(_winapi.CloseHandle, handle)
            raise RuntimeError("lock lost")

        with pytest.raises(RuntimeError, match="lock lost"):
            atomic_write(tmp_path / "config.toml", b"updated", before_replace=abort)
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name != "nt", reason="Windows file disposition classes")
@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_3281_atomic_write_without_extended_disposition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    import ctypes

    from wgsextract_cli.core._atomic_write import atomic_write

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    set_info = kernel.SetFileInformationByHandle

    def ordinary_only(handle, info_class, data, size):
        if info_class == 21:  # FileDispositionInfoEx unsupported by this provider.
            ctypes.set_last_error(87)
            return 0
        return set_info(handle, info_class, data, size)

    def abort() -> None:
        raise RuntimeError("lock lost")

    target = tmp_path / "config.toml"
    with monkeypatch.context() as patch:
        patch.setattr(kernel, "SetFileInformationByHandle", ordinary_only)
        patch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel)
        with pytest.raises(RuntimeError, match="lock lost"):
            atomic_write(target, b"stale", new_mode=mode, before_replace=abort)
    assert not list(tmp_path.iterdir())
    atomic_write(target, b"updated", new_mode=mode)
    try:
        assert target.read_bytes() == b"updated"
        assert target.stat().st_mode & stat.S_IWRITE == mode & stat.S_IWRITE
    finally:
        target.chmod(stat.S_IWRITE)


@pytest.mark.parametrize("failure", ["fsync", "before_replace"])
def test_3281_atomic_write_uses_allocated_file_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from wgsextract_cli.core._atomic_write import atomic_write

    real_fstat = os.fstat

    def delayed_file_id(fileno: int) -> os.stat_result:
        # Simulate a filesystem that changes the file ID on first allocation.
        info = real_fstat(fileno)
        if info.st_size:
            return info
        fields = list(info)
        fields[stat.ST_INO] = info.st_ino ^ 1
        return os.stat_result(fields)

    def abort(*args: object) -> None:
        raise OSError("save interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", delayed_file_id)
        if failure == "fsync":
            patch.setattr(os, "fsync", abort)
        with pytest.raises(OSError, match="save interrupted"):
            atomic_write(
                tmp_path / "config.toml",
                b"updated",
                before_replace=abort if failure == "before_replace" else None,
            )
    assert not list(tmp_path.iterdir())


def test_3281_atomic_write_keeps_flush_error_if_identity_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from wgsextract_cli.core._atomic_write import atomic_write

    real_fdopen = os.fdopen

    @contextlib.contextmanager
    def fail_flush(*args, **kwargs):
        with real_fdopen(*args, **kwargs) as stream, monkeypatch.context() as patch:
            writer = Mock(wraps=stream)
            writer.flush.side_effect = OSError("flush failed")
            patch.setattr(os, "fstat", Mock(side_effect=OSError("stat failed")))
            yield writer

    monkeypatch.setattr(os, "fdopen", fail_flush)
    with pytest.raises(OSError, match="flush failed") as failure:
        atomic_write(tmp_path / "config.toml", b"updated")
    assert any("identity" in note for note in failure.value.__notes__)
    (partial,) = tmp_path.glob(".config.*.partial.toml")
    assert partial.read_bytes() == b"updated"


def test_3281_atomic_write_leaves_colliding_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    from wgsextract_cli.core._atomic_write import atomic_write

    token = uuid.uuid4()
    partial = tmp_path / f".config.{token.hex}.partial.toml"
    partial.write_bytes(b"unrelated")
    monkeypatch.setattr(uuid, "uuid4", lambda: token)
    with pytest.raises(FileExistsError):
        atomic_write(tmp_path / "config.toml", b"updated")
    assert partial.read_bytes() == b"unrelated"


@pytest.mark.parametrize("substitute", ["file", "symlink", "hardlink"])
def test_3281_atomic_write_leaves_substituted_partial(
    tmp_path: Path, substitute: str
) -> None:
    from wgsextract_cli.core._atomic_write import atomic_write

    target = tmp_path / "config.toml"
    target.write_bytes(b"original")
    neighbor = tmp_path / "neighbor"
    neighbor.write_bytes(b"unrelated")
    neighbor.chmod(stat.S_IREAD)
    original_mode = neighbor.stat().st_mode

    def abort() -> None:
        (partial,) = tmp_path.glob(".config.*.partial.toml")
        partial.rename(tmp_path / "moved")
        if substitute == "symlink":
            try:
                partial.symlink_to(neighbor)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    pytest.skip("Windows symlink privilege unavailable")
                raise
        elif substitute == "hardlink":
            partial.hardlink_to(neighbor)
        else:
            partial.write_bytes(b"unrelated")
        raise RuntimeError("lock lost")

    try:
        with pytest.raises(RuntimeError, match="lock lost") as failure:
            atomic_write(target, b"updated", before_replace=abort)
        assert any("identity" in note for note in failure.value.__notes__)
        (remaining,) = tmp_path.glob(".config.*.partial.toml")
        assert remaining.read_bytes() == b"unrelated"
        assert neighbor.stat().st_mode == original_mode
        assert target.read_bytes() == b"original"
    finally:
        neighbor.chmod(stat.S_IREAD | stat.S_IWRITE)


def test_atomic_alignment_retires_basename_index_and_config_leaves_neighbors(tmp_path):
    from wgsextract_cli.core.atomic_output import atomic_write

    output = tmp_path / "alignment.bam"
    alternate = output.with_suffix(".bai")
    alternate.write_bytes(b"stale index")
    with atomic_output(output) as staged:
        Path(staged).write_bytes(b"new BAM")
    assert not alternate.exists()
    config_file = tmp_path / "config.toml"
    neighbor = Path(str(config_file) + ".idx")
    neighbor.write_bytes(b"unrelated data")
    atomic_write(config_file, b"cpu_threads = 1\n")
    assert neighbor.read_bytes() == b"unrelated data"


@pytest.mark.skipif(os.name != "posix", reason="POSIX umask permission bits")
def test_1214_atomic_replacement_keeps_group_write_under_restrictive_umask(tmp_path):
    existing = tmp_path / "existing.toml"
    existing.write_bytes(b"old")
    existing.chmod(0o664)
    new = tmp_path / "new.toml"
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import sys
from wgsextract_cli.core.atomic_output import atomic_write

os.umask(0o077)
for filename in sys.argv[1:]:
    atomic_write(filename, b"updated", new_mode=0o666)
""",
            str(existing),
            str(new),
        ],
        check=True,
    )
    assert existing.read_bytes() == new.read_bytes() == b"updated"
    assert stat.S_IMODE(existing.stat().st_mode) == 0o664
    assert stat.S_IMODE(new.stat().st_mode) == 0o600


@pytest.mark.parametrize("backend", ["parabricks", "ultima"])
def test_atomic_special_alignment_failure_preserves_the_existing_bam(
    tmp_path, monkeypatch, backend
):
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    from wgsextract_cli.commands.alignment import backends, gpu
    from wgsextract_cli.commands.reads import align
    from wgsextract_cli.core import gatk_engines, parabricks
    from wgsextract_cli.core.alignment import samtools_commands
    from wgsextract_cli.core.atomic_output import atomic_output_mode

    output = tmp_path / "sample_aligned.bam"
    output.write_bytes(b"previous BAM")
    setup = align._AlignSetup(
        "1", "256M", str(tmp_path), "reference", "sample", "reads"
    )
    monkeypatch.setattr(backends, "get_tool_path", lambda tool: tool)
    monkeypatch.setattr(gatk_engines, "resolve_gatk_tool", lambda: ("gatk", False))
    monkeypatch.setattr(samtools_commands, "samtools_sort_consolidates", lambda: True)
    monkeypatch.setattr(backends, "run_pipeline", lambda *args, **kwargs: None)
    monkeypatch.setattr(parabricks, "host_path", str)
    written: list[Path] = []

    def interrupted(command, *args, **kwargs):
        option = "--out-bam" if backend == "parabricks" else "-O"
        argv = args[0] if backend == "parabricks" else command
        staged = Path(argv[argv.index(option) + 1])
        assert staged != output
        staged.write_bytes(b"truncated BAM")
        written.append(staged)
        raise RuntimeError("interrupted special alignment")

    monkeypatch.setattr(parabricks, "run_pbrun", interrupted)
    monkeypatch.setattr(
        gpu if backend == "parabricks" else backends, "run_command", interrupted
    )
    with (
        atomic_output_mode(True),
        pytest.raises(RuntimeError, match="^interrupted special alignment$"),
    ):
        if backend == "parabricks":
            align._gpu_align(
                align.AlignJob(format="BAM", r1="reads"), setup, "fq2bam", [], []
            )
        else:
            align._sort_and_mark_ultima([], str(output), setup, "BAM", str(tmp_path))
    assert len(written) == 1
    assert not written[0].exists()
    assert output.read_bytes() == b"previous BAM"
    assert set(tmp_path.iterdir()) == {output}


_INTERRUPTED_FASTQ = """\
import os, sys

args = sys.argv[1:]
if args[:1] == ["fastq"]:
    for flag in ("-1", "-2", "-s", "-0"):
        if flag in args:
            open(args[args.index(flag) + 1], "wb").write(b"partial FASTQs")
    sys.exit("samtools fastq interrupted")
os.execv({real!r}, [{real!r}, *args])
"""


@needs_tools("samtools")
def test_atomic_singleton_extraction_failure_preserves_previous_fastqs(
    tmp_path, monkeypatch
):
    reads = [f"u{i}\t{flag}\t*\t0\t0\t*\t*\t0\t0\tACGTACGT\tIIIIIIII"
             for i, flag in ((1, 77), (1, 141), (2, 4))]  # fmt: skip
    bam = sam_to_bam(["@HD\tVN:1.6\tSO:unsorted", *reads], tmp_path / "in.bam")
    outdir = tmp_path / "out"
    outdir.mkdir()
    previous = [
        outdir / f"in_unmapped_{tag}.fastq.gz"
        for tag in ("R1", "R2", "SE", "singletons")
    ]
    for path in previous:
        path.write_bytes(b"previous FASTQs")
    require_bare_name_fakes()
    real = shutil.which("samtools")
    if not real:
        pytest.skip("the forwarding fake needs samtools on PATH")
    python_tool(tmp_path / "bin", "samtools", _INTERRUPTED_FASTQ.format(real=real))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    with pytest.raises(SystemExit) as error:
        main(["reads", "extract", "--region", "unmapped", "--input", bam, "--fastq", "--atomic-output",
              "--outdir", str(outdir), "--config", str(tmp_path / "config.toml")])  # fmt: skip
    assert error.value.code != 0
    assert all(path.read_bytes() == b"previous FASTQs" for path in previous)
    assert {
        p.name for p in outdir.iterdir() if not p.match(".wgse_publish-*.guard")
    } == {
        "in_unmapped.bam",
        "manifests",
        *(p.name for p in previous),
    }
    assert (outdir / "manifests" / "in_unmapped.bam.manifest.json").is_file()


def _hold_two_publications(final, pipe):
    for _ in range(2):
        with publication_lock(final):
            pipe.send("held")
            assert pipe.poll(30)
            pipe.recv()
        pipe.send("released")


def test_publication_waiter_cannot_enter_on_a_retired_guard(tmp_path, monkeypatch):
    final = tmp_path / "calls.vcf.gz"
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    holder = context.Process(target=_hold_two_publications, args=(final, child))
    holder.start()
    child.close()
    try:
        assert parent.poll(30) and parent.recv() == "held"
        (guard,) = tmp_path.glob(".wgse_publish-*.guard")
        replaced = False

        def hand_over():
            nonlocal replaced
            parent.send("release")
            assert parent.poll(10) and parent.recv() == "released"
            assert parent.poll(10) and parent.recv() == "held"
            replaced = True

        if os.name != "nt":
            # Force a waiter to retain the old fd across unlink and recreation.
            real_open = os.open

            def open_before_handover(path, *args, **kwargs):
                fd = real_open(path, *args, **kwargs)
                if path == guard and not replaced:
                    hand_over()
                return fd

            monkeypatch.setattr(os, "open", open_before_handover)

        attempts = 0

        def checkpoint():
            nonlocal attempts
            attempts += 1
            # Windows waiters have no handle. Replace between open attempts.
            if os.name == "nt" and attempts == 2:
                hand_over()

        with pytest.raises(LockTimeoutError):
            with publication_lock(final, checkpoint=checkpoint, timeout=0.5):
                pytest.fail("waiter entered while another publisher held the new guard")
        assert replaced and guard.exists()
    finally:
        holder.terminate()
        holder.join(10)
        parent.close()
    # A crash leaves an unlocked inode on POSIX. The next writer reuses it.
    assert not holder.is_alive()
    with publication_lock(final):
        assert guard.exists()
    assert not guard.exists()


def test_live_builder_is_not_evicted_by_a_wait_timeout(tmp_path):
    lock = str(tmp_path / "index.lock")
    with build_lock(lock), pytest.raises(WGSExtractError, match="Timed out"):
        with build_lock(lock, timeout=0.01):
            pytest.fail("a live builder was evicted")
    assert not Path(lock).exists()


def test_dead_builder_lock_is_reclaimed(tmp_path):
    lock = tmp_path / "index.lock"
    lock.write_text(
        json.dumps({"pid": 2147483647, "created": 0, "host": socket.gethostname()}),
        encoding="utf-8",
    )
    with build_lock(str(lock), timeout=0.01):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


def test_1214_remote_builder_lock_expires_only_when_stale(tmp_path, monkeypatch):
    lock = tmp_path / "shared.index.lock"
    hostname = socket.gethostname()
    lock.write_text(
        json.dumps({"pid": os.getpid(), "created": 0, "host": hostname}),
        encoding="utf-8",
    )
    monkeypatch.setattr(socket, "gethostname", lambda: f"{hostname}-peer")
    with pytest.raises(WGSExtractError, match="Timed out"):
        with build_lock(str(lock), timeout=0):
            pytest.fail("a fresh remote builder was evicted")

    old = time.time() - 14 * 24 * 60 * 60
    os.utime(lock, (old, old))
    with build_lock(str(lock), timeout=0):
        assert (
            json.loads(lock.read_text(encoding="utf-8"))["host"] == socket.gethostname()
        )
    assert not lock.exists()


def test_1214_live_builder_renews_lock_on_shared_storage(tmp_path, monkeypatch):
    lock = tmp_path / "shared.index.lock"
    tick = threading.Event()
    refreshed = threading.Event()
    real_wait = threading.Event.wait
    first = True

    def advance_heartbeat(event, timeout=None):
        nonlocal first
        if threading.current_thread().name != "builder-lock-heartbeat":
            return real_wait(event, timeout)
        if first:
            first = False
            assert real_wait(tick, 5)
            return event.is_set()
        refreshed.set()
        return real_wait(event, timeout)

    monkeypatch.setattr(threading.Event, "wait", advance_heartbeat)
    with build_lock(str(lock), timeout=0):
        old = time.time() - 14 * 24 * 60 * 60
        os.utime(lock, (old, old))
        tick.set()
        assert refreshed.wait(5)
        hostname = socket.gethostname()
        monkeypatch.setattr(socket, "gethostname", lambda: f"{hostname}-peer")
        with pytest.raises(WGSExtractError, match="Timed out"):
            with build_lock(str(lock), timeout=0):
                pytest.fail("a renewed remote builder was evicted")


def test_1214_zero_wait_can_release_contended_builder_lock(tmp_path, monkeypatch):
    lock = tmp_path / "shared.index.lock"
    with contextlib.ExitStack() as contender:
        with build_lock(str(lock), timeout=0):
            contender.enter_context(exclusive_lock(lock))
            monkeypatch.setattr(time, "sleep", lambda _: contender.close())
        assert not lock.exists()


def test_1214_builder_release_error_does_not_mask_body_error(tmp_path):
    lock = tmp_path / "shared.index.lock"
    with pytest.raises(RuntimeError, match="build failed"):
        with build_lock(str(lock), timeout=0):
            lock.unlink()
            lock.mkdir()
            raise RuntimeError("build failed")


def test_1214_builder_wait_message_preserves_name_without_lock_suffix(tmp_path, caplog):
    lock = tmp_path / "shared.index"
    with build_lock(str(lock)), caplog.at_level(logging.INFO):
        with pytest.raises(WGSExtractError, match="Timed out"):
            with build_lock(str(lock), timeout=0.1):
                pytest.fail("a live builder was evicted")
    assert any(f"building {lock}" in message for message in caplog.messages)


@pytest.mark.skipif(os.name == "nt", reason="POSIX umask permission bits")
@pytest.mark.parametrize("mask", [0o002, 0o022, 0o077])
def test_1065_shared_library_lock_permissions_honour_umask(tmp_path, mask):
    lock = tmp_path / "hg19ToHg38.over.chain.gz.lock"
    guard = Path(f"{lock}.guard")
    modes = subprocess.check_output(
        [
            sys.executable,
            "-c",
            """
import json
import os
import stat
import sys
from pathlib import Path
from wgsextract_cli.core.file_lock import build_lock

lock = Path(sys.argv[1])
os.umask(int(sys.argv[2]))
with build_lock(str(lock)):
    print(json.dumps([
        stat.S_IMODE(lock.stat().st_mode),
        stat.S_IMODE(Path(f"{lock}.guard").stat().st_mode),
    ]))
""",
            str(lock),
            str(mask),
        ],
        text=True,
        encoding="utf-8",
    )
    assert json.loads(modes) == [0o666 & ~mask, 0o666 & ~mask]
    with exclusive_lock(lock):
        assert stat.S_IMODE(guard.stat().st_mode) == 0o666 & ~mask
    assert not lock.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_1065_unreadable_legacy_guard_names_file_and_remedy(tmp_path):
    lock = tmp_path / "hg19ToHg38.over.chain.gz.lock"
    guard = Path(f"{lock}.guard")
    guard.touch(mode=0o600)
    guard.chmod(0)
    try:
        # Root bypasses mode bits, so it cannot reproduce another user's EACCES.
        if os.access(guard, os.R_OK | os.W_OK):
            pytest.skip("this account bypasses file permissions")
        with pytest.raises(WGSExtractError) as error, build_lock(str(lock)):
            pytest.fail("locking must not be skipped on permission errors")
        message = str(error.value)
        assert str(guard) in message
        assert "owner or administrator" in message
        assert "read/write access" in message
        assert "Do not delete" in message
        assert isinstance(error.value.__cause__, PermissionError)
        assert guard.exists()
        assert not lock.exists()
    finally:
        guard.chmod(0o600)


@pytest.mark.parametrize("concurrent_creator", [False, True])
def test_1065_shared_guard_in_sticky_directory_keeps_locking(
    tmp_path, monkeypatch, concurrent_creator
):
    lock = tmp_path / "chain.gz.lock"
    guard = Path(f"{lock}.guard")
    if not concurrent_creator:
        guard.touch()
    real_open = os.open

    def protected_open(path, flags, *args, **kwargs):
        if Path(path) == guard:
            if concurrent_creator and not guard.exists() and flags & os.O_CREAT:
                created = real_open(guard, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
                os.close(created)
            # Linux protected_regular rejects O_CREAT on another user's guard,
            # but O_EXCL still reports EEXIST. Simulate this OS boundary without
            # requiring administrator privileges or a second local account.
            if guard.exists() and flags & os.O_CREAT and not flags & os.O_EXCL:
                raise PermissionError(errno.EACCES, "Permission denied", str(guard))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", protected_open)
    with exclusive_lock(lock):
        inode = guard.stat().st_ino
        with pytest.raises(WGSExtractError, match="Timed out"):
            with exclusive_lock(lock, timeout=0.01):
                pytest.fail("the existing guard must still serialize callers")
    assert guard.stat().st_ino == inode


def test_concurrent_stale_lock_reclaimers_never_evict_a_new_owner(
    tmp_path, monkeypatch
):
    from wgsextract_cli.core.file_lock import exclusive_lock

    lock = tmp_path / "index.lock"
    guard = tmp_path / "index.lock.guard"
    lock.write_text(
        json.dumps({"pid": 2147483647, "created": 0, "host": socket.gethostname()}),
        encoding="utf-8",
    )
    owner = json.dumps(
        {
            "pid": os.getpid(),
            "created": psutil.Process().create_time(),
            "host": socket.gethostname(),
        }
    )
    errors = []
    second_waiting = threading.Event()
    second_tid: list[int] = []
    real_open = os.open

    def notice_second_guard_open(path, flags, mode=0o777, **kwargs):
        fd = real_open(path, flags, mode, **kwargs)
        if (
            second_tid
            and threading.get_ident() == second_tid[0]
            and Path(path) == guard
        ):
            second_waiting.set()
        return fd

    monkeypatch.setattr(os, "open", notice_second_guard_open)

    def second_reclaimer():
        second_tid.append(threading.get_ident())
        try:
            with build_lock(str(lock), timeout=0.2):
                pass
        except WGSExtractError as error:
            errors.append(error)

    # The first reclaimer replaces the dead owner's record while holding the
    # lock; the second, arriving meanwhile, must see the new owner.
    with exclusive_lock(lock):
        second = threading.Thread(target=second_reclaimer)
        second.start()
        assert second_waiting.wait(5)
        lock.write_text(owner, encoding="utf-8")
    second.join(5)
    assert not second.is_alive()
    assert len(errors) == 1 and "Timed out" in str(errors[0])
    assert lock.read_text(encoding="utf-8") == owner


_INTERRUPTED_BWA = """\
import sys

open(sys.argv[sys.argv.index("-p") + 1] + ".bwt", "w").write("partial staged index")
sys.exit("bwa index interrupted")
"""


@needs_tools("bwa")
def test_interrupted_bwa_build_is_not_trusted_and_next_run_rebuilds(
    tmp_path, monkeypatch
):
    reference = tmp_path / "tiny.fa"
    reference.write_text(">chrTiny\nACGTACGTACGT\n", encoding="utf-8")
    ref = str(reference)
    # This was the old success criterion, even though the rest is missing.
    Path(ref + ".bwt").write_text("incomplete", encoding="utf-8")
    assert not bwa_index.has_index(ref, bwa_index.INDEX_SUFFIXES, "bwa")

    require_bare_name_fakes()
    path = os.environ["PATH"]
    python_tool(tmp_path / "bin", "bwa", _INTERRUPTED_BWA)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{path}")
    clear_tool_caches()
    with pytest.raises(WGSExtractError):
        bwa_index.ensure_index(ref)
    monkeypatch.setenv("PATH", path)
    clear_tool_caches()
    assert not bwa_index.has_index(ref, bwa_index.INDEX_SUFFIXES, "bwa")
    assert Path(ref + ".bwt").read_text(encoding="utf-8") == "incomplete"
    bwa_index.ensure_index(ref)
    assert bwa_index.has_index(ref, bwa_index.INDEX_SUFFIXES, "bwa")
    assert Path(ref + ".bwa.complete").is_file()
    assert not list(tmp_path.glob(".tiny.fa.bwa-index-*"))


@pytest.mark.parametrize(
    "command", [["inspect"], ["call", "small"], ["microarray", "make"]]
)
def test_bad_alignment_fails_cleanly_before_inference(tmp_path, command, capsys):
    bad = tmp_path / "bad.bam"
    bad.write_bytes(b"not a BAM")
    with pytest.raises(SystemExit) as error:
        main([*command, "--input", str(bad), "--config", str(tmp_path / "config.toml")])
    assert error.value.code == 1
    message = capsys.readouterr().err
    assert "Invalid alignment input" in message
    assert "unexpected error" not in message.lower()
    assert "CalledProcessError" not in message
    assert "called as for a woman" not in message


def test_atomic_alignment_failure_keeps_the_previous_bam(tmp_path, monkeypatch):
    from wgsextract_cli.commands.alignment import output as alignment_output
    from wgsextract_cli.commands.reads import align
    from wgsextract_cli.core.atomic_output import atomic_output_mode

    output = tmp_path / "alignment.bam"
    output.write_bytes(b"previous valid BAM")
    index = Path(str(output) + ".bai")
    index.write_bytes(b"previous index")

    def interrupted(stages, **kwargs):
        sort = stages[-1]
        bam, _, bai = sort[sort.index("-o") + 1].partition("##idx##")
        Path(bam).write_bytes(b"interrupted BAM")
        Path(bai).write_bytes(b"interrupted index")
        raise RuntimeError("interrupted alignment")

    monkeypatch.setattr(alignment_output, "run_pipeline", interrupted)
    with atomic_output_mode(True), pytest.raises(RuntimeError):
        align.run_streamed_alignment(
            ["bwa", "mem", "reference", "reads"],
            str(output),
            threads="1",
            memory="256M",
            fmt="BAM",
            ref="reference",
            duplicates=None,
        )
    assert output.read_bytes() == b"previous valid BAM"
    assert index.read_bytes() == b"previous index"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "alignment.bam",
        "alignment.bam.bai",
    ]


@pytest.mark.parametrize("extension", ["bam", "cram"])
def test_failed_atomic_alignment_index_never_publishes_partial_sidecar(
    tmp_path, monkeypatch, extension
):
    from wgsextract_cli.commands.alignment import output as alignment_output
    from wgsextract_cli.commands.reads import align
    from wgsextract_cli.core.atomic_output import atomic_output_mode

    output = tmp_path / f"alignment.{extension}"
    output.write_bytes(b"completed alignment")
    suffix = ".crai" if extension == "cram" else ".bai"
    index = Path(str(output) + suffix)
    index.write_bytes(b"previous valid index")

    def interrupted(_path, *, threads, index):
        Path(index).write_bytes(b"partial index")
        raise RuntimeError("interrupted indexing")

    monkeypatch.setattr(alignment_output, "run_sam_index", interrupted)
    with atomic_output_mode(True), pytest.raises(RuntimeError):
        align._index_output(str(output))
    assert index.read_bytes() == b"previous valid index"
    assert set(tmp_path.iterdir()) == {output, index}


@needs_tools("samtools")
def test_2758_reheader_bam_indexing_failure_keeps_published_bam_and_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.alignment import output as alignment_output

    bam = tmp_path / "sample_aligned.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:1000",
            "@RG\tID:rg1\tPL:PACBIO",
            "r1\t0\tchr1\t10\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\tRG:Z:rg1",
        ],
        bam,
    )
    bam.with_suffix(".sam").unlink()
    bai = Path(f"{bam}.bai")
    original_bam = bam.read_bytes()
    original_bai = bai.read_bytes()

    def interrupted_index(file_path, threads="1", *, index=None, prefer_sambamba=True):
        target = Path(index) if index is not None else Path(f"{file_path}.bai")
        target.write_bytes(b"corrupt partial index")
        raise RuntimeError("interrupted reheader indexing")

    monkeypatch.setattr(alignment_output, "run_sam_index", interrupted_index)
    with pytest.raises(RuntimeError, match="interrupted reheader indexing"):
        alignment_output._ensure_read_group_sample(
            str(bam), "NA12878", str(tmp_path / "ref.fa")
        )
    assert bam.read_bytes() == original_bam
    assert bai.read_bytes() == original_bai
    assert set(tmp_path.iterdir()) == {bam, bai}


def test_2758_reheader_bam_rewrite_failure_keeps_published_bam_and_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from wgsextract_cli.commands.alignment import output as alignment_output

    bam = tmp_path / "sample_aligned.bam"
    bai = Path(f"{bam}.bai")
    bam.write_bytes(b"original bam bytes")
    bai.write_bytes(b"original bai bytes")

    def fake_run_command(cmd, **kwargs):
        if cmd[:2] == ["samtools", "view"]:
            return SimpleNamespace(stdout="@HD\tVN:1.6\n@RG\tID:rg1\tPL:PACBIO\n")
        if cmd[:2] == ["samtools", "reheader"]:
            kwargs["stdout"].write(b"truncated reheadered bam")
            raise RuntimeError("interrupted reheader")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(alignment_output, "run_command", fake_run_command)
    with pytest.raises(RuntimeError, match="interrupted reheader"):
        alignment_output._ensure_read_group_sample(
            str(bam), "NA12878", str(tmp_path / "ref.fa")
        )
    assert bam.read_bytes() == b"original bam bytes"
    assert bai.read_bytes() == b"original bai bytes"
    assert set(tmp_path.iterdir()) == {bam, bai}


@needs_tools("samtools")
def test_2758_reheader_bam_replaces_bam_and_index_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.alignment import output as alignment_output

    bam = tmp_path / "sample_aligned.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:1000",
            "@RG\tID:rg1\tPL:PACBIO",
            "r1\t0\tchr1\t10\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\tRG:Z:rg1",
        ],
        bam,
    )
    bam.with_suffix(".sam").unlink()
    bai = Path(f"{bam}.bai")
    original_bam = bam.read_bytes()
    original_bai = bai.read_bytes()
    real_run_sam_index = alignment_output.run_sam_index
    indexed_paths: list[Path] = []

    def observe_index(file_path, *args, **kwargs):
        indexed_paths.append(Path(file_path))
        assert Path(file_path) != bam
        assert bam.read_bytes() == original_bam
        assert bai.read_bytes() == original_bai
        return real_run_sam_index(file_path, *args, **kwargs)

    monkeypatch.setattr(alignment_output, "run_sam_index", observe_index)
    alignment_output._ensure_read_group_sample(
        str(bam), "NA12878", str(tmp_path / "ref.fa")
    )
    assert len(indexed_paths) == 1
    header = run_command(
        ["samtools", "view", "-H", str(bam)], capture_output=True
    ).stdout
    assert "SM:NA12878" in header
    assert bam.read_bytes() != original_bam
    assert bai.read_bytes() != original_bai
    idxstats = run_command(
        ["samtools", "idxstats", str(bam)], capture_output=True
    ).stdout
    assert "chr1\t1000\t1\t0" in idxstats
    assert set(tmp_path.iterdir()) == {bam, bai}


@needs_tools("samtools")
@pytest.mark.parametrize("target_kind", ["bam", "bai"])
def test_2758_reheader_interrupt_right_after_bam_rename_restores_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_kind: str
) -> None:
    from wgsextract_cli.commands.alignment import output as alignment_output

    bam = tmp_path / "sample_aligned.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:1000",
            "@RG\tID:rg1\tPL:PACBIO",
            "r1\t0\tchr1\t10\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\tRG:Z:rg1",
        ],
        bam,
    )
    bam.with_suffix(".sam").unlink()
    bai = Path(f"{bam}.bai")
    original_bam = bam.read_bytes()
    original_bai = bai.read_bytes()
    real_replace = os.replace
    interrupted = False
    watched = bam if target_kind == "bam" else bai

    def interrupted_replace(source, target):
        nonlocal interrupted
        real_replace(source, target)
        if Path(target) == watched and not interrupted:
            interrupted = True
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", interrupted_replace)
    with pytest.raises(KeyboardInterrupt):
        alignment_output._ensure_read_group_sample(
            str(bam), "NA12878", str(tmp_path / "ref.fa")
        )
    assert interrupted
    assert bam.read_bytes() == original_bam
    assert bai.read_bytes() == original_bai
    assert set(tmp_path.iterdir()) == {bam, bai}


@needs_tools("samtools")
def test_2758_reheader_without_hardlinks_restores_pair_on_index_publish_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.alignment import output as alignment_output

    bam = tmp_path / "sample_aligned.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:1000",
            "@RG\tID:rg1\tPL:PACBIO",
            "r1\t0\tchr1\t10\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\tRG:Z:rg1",
        ],
        bam,
    )
    bam.with_suffix(".sam").unlink()
    bai = Path(f"{bam}.bai")
    original_bam = bam.read_bytes()
    original_bai = bai.read_bytes()
    if os.name == "posix":
        bam.chmod(0o600)
        bai.chmod(0o600)
    real_replace = os.replace

    def refused_link(src, dst):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    saw_primary_replace = False

    def failing_index_replace(source, target):
        nonlocal saw_primary_replace
        assert Path(source) != bam
        if Path(target) == bam and not Path(source).name.endswith(".previous"):
            saw_primary_replace = True
            backup = Path(f"{source}.previous")
            assert backup.is_file()
            if os.name == "posix":
                assert stat.S_IMODE(backup.stat().st_mode) == 0o600
            assert bam.is_file()
            assert bam.read_bytes() == original_bam
        if Path(target) == bai and Path(source).suffix == ".bai":
            if ".previous-" not in Path(source).name:
                raise OSError("index publish failed")
        real_replace(source, target)

    monkeypatch.setattr(os, "link", refused_link)
    monkeypatch.setattr(os, "replace", failing_index_replace)
    with pytest.raises(OSError, match="index publish failed"):
        alignment_output._ensure_read_group_sample(
            str(bam), "NA12878", str(tmp_path / "ref.fa")
        )
    assert saw_primary_replace
    assert bam.read_bytes() == original_bam
    assert bai.read_bytes() == original_bai
    if os.name == "posix":
        assert stat.S_IMODE(bam.stat().st_mode) == 0o600
        assert stat.S_IMODE(bai.stat().st_mode) == 0o600
    assert set(tmp_path.iterdir()) == {bam, bai}


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@needs_tools("samtools")
def test_2758_reheader_keeps_private_bam_private_during_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.alignment import output as alignment_output

    bam = tmp_path / "sample_aligned.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:1000",
            "@RG\tID:rg1\tPL:PACBIO",
            "r1\t0\tchr1\t10\t60\t10M\t*\t0\t0\tACGTACGTAC\tIIIIIIIIII\tRG:Z:rg1",
        ],
        bam,
    )
    bam.with_suffix(".sam").unlink()
    bai = Path(f"{bam}.bai")
    bam.chmod(0o600)
    bai.chmod(0o600)
    real_run_sam_index = alignment_output.run_sam_index
    observed: list[tuple[int, int]] = []

    def observe_private_staging(file_path, *args, **kwargs):
        staged = Path(file_path)
        staged_index = Path(kwargs["index"])
        assert staged.parent != tmp_path
        assert staged_index.parent == staged.parent
        dir_mode = stat.S_IMODE(staged.parent.stat().st_mode)
        file_mode = stat.S_IMODE(staged.stat().st_mode)
        observed.append((dir_mode, file_mode))
        return real_run_sam_index(file_path, *args, **kwargs)

    monkeypatch.setattr(alignment_output, "run_sam_index", observe_private_staging)
    alignment_output._ensure_read_group_sample(
        str(bam), "NA12878", str(tmp_path / "ref.fa")
    )
    assert observed == [(0o700, 0o600)]
    assert stat.S_IMODE(bam.stat().st_mode) == 0o600
    assert stat.S_IMODE(bai.stat().st_mode) == 0o600
    assert set(tmp_path.iterdir()) == {bam, bai}


def test_tool_failure_is_clean_and_keeps_recovery_attributes():
    with pytest.raises(
        WGSExtractError, match=r"failed \(exit 7\): useful diagnostic"
    ) as error:
        run_command(
            [
                sys.executable,
                "-c",
                "import sys;sys.stderr.write('useful diagnostic');sys.exit(7)",
            ]
        )
    assert isinstance(error.value, subprocess.CalledProcessError)
    assert error.value.returncode == 7


def test_tool_stderr_progress_is_visible_before_completion(tmp_path, monkeypatch):
    import io

    progress = threading.Event()
    acknowledge = tmp_path / "acknowledge"
    errors = []

    class Listener(io.StringIO):
        def write(self, text):
            if "progress" in text:
                progress.set()
            return super().write(text)

    monkeypatch.setattr(sys, "stderr", Listener())

    def execute():
        try:
            run_command(
                [
                    sys.executable,
                    "-c",
                    "import sys,time;from pathlib import Path;"
                    "sys.stderr.write('progress\\n');sys.stderr.flush();"
                    f"ack=Path({str(acknowledge)!r});deadline=time.monotonic()+20;"
                    "\nwhile not ack.exists() and time.monotonic()<deadline: time.sleep(.01)\n",
                ]
            )
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=execute)
    thread.start()
    try:
        assert progress.wait(10)
        assert thread.is_alive()
    finally:
        acknowledge.touch()
        thread.join(10)
    assert not thread.is_alive()
    assert not errors


def test_config_prompt_never_reads_a_noninteractive_pipe(monkeypatch, tmp_path, capsys):
    from wgsextract_cli.cli.parser import bootstrap_default_config

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("blocking prompt"))
    bootstrap_default_config(tmp_path / "config.toml")
    assert "in a terminal" in capsys.readouterr().out


def test_config_save_interruption_preserves_file(monkeypatch):
    path = config.get_config_path()
    path.write_text("cpu_threads = 2\n", encoding="utf-8")
    before = set(path.parent.iterdir())

    def interrupted(*args):
        raise OSError("interrupted publication")

    monkeypatch.setattr("wgsextract_cli.core.atomic_output.os.replace", interrupted)
    with pytest.raises(OSError):
        config.save_config({"cpu_threads": 4})
    assert path.read_text(encoding="utf-8") == "cpu_threads = 2\n"
    assert set(path.parent.iterdir()) == before


def test_unknown_config_key_warns_once_with_a_suggestion(caplog):
    config.get_config_path().write_text(
        "refernce_library = 'reference'\n", encoding="utf-8"
    )
    config.load_config()
    config.load_config()
    assert caplog.text.count("Unknown setting 'refernce_library'") == 1
    assert "Did you mean 'reference_library'?" in caplog.text


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
def test_atomic_output_finalize_failure_restores_previous_files(
    tmp_path, existing, indexed
):
    final = tmp_path / "result.bam"
    index = Path(str(final) + ".bai")
    if existing:
        final.write_bytes(b"old alignment")
        if indexed:
            index.write_bytes(b"old index")
    before = {p: p.read_bytes() for p in (final, index) if p.exists()}
    calls = []

    def finalize():
        assert final.read_bytes() == b"new alignment"
        if indexed:
            assert index.read_bytes() == b"new index"
        calls.append(True)
        raise OSError("cannot save ownership")

    with pytest.raises(OSError, match="cannot save ownership"):
        with atomic_output(final, finalize=finalize) as staged:
            Path(staged).write_bytes(b"new alignment")
            if indexed:
                Path(staged + ".bai").write_bytes(b"new index")
    assert calls == [True]
    assert {p: p.read_bytes() for p in (final, index) if p.exists()} == before
    assert set(tmp_path.iterdir()) == set(before)
