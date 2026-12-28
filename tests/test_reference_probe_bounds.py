"""#2291: the reference probe's bounds in the shared selection helpers.

Preflight runs ``ReferenceLibrary`` in probe mode
(``resolve_metadata_reference``); execution runs the same helpers unbounded.
"""

from __future__ import annotations

import builtins
import gzip
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam
from wgsextract_cli.commands.realignment.preparation import _input_cram_reference
from wgsextract_cli.core import config, runtime
from wgsextract_cli.core import paths as core_paths
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.alignment.metadata import cram_encoded_with
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
from wgsextract_cli.core.ref_library import resolver
from wgsextract_cli.core.ref_library.assets import (
    MAX_INDEX_BYTES,
    ReferenceProbe,
    ReferenceProbeLimit,
    fasta_index_build,
    reference_dict_path,
    reference_fasta_candidates,
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.bounded import ProbedReference, unconfirmed_message
from wgsextract_cli.core.ref_library.resolver import (
    ReferenceLibrary,
    ReferenceSelection,
    resolve_metadata_reference,
)
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.variant_files import calculate_bam_md5
from wgsextract_cli.core.vcf_repair import probe_vcf_header
from wgsextract_cli.server.job_paths import Submission, prepare_submission
from wgsextract_cli.server.operation_specs import spec_operations as operations
from wgsextract_cli.server.path_guard import PathGuard, RequestError
from wgsextract_cli.server.preflight import inspect_submission
from wgsextract_cli.server.reference_probe import (
    local_reference,
    realign_source_reference,
    y_mt_reference,
)


def test_2291_an_unstattable_dict_counts_as_missing_in_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "custom.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    dict_path = Path(reference_dict_path(fasta))
    dict_path.write_text("@SQ\tSN:chr1\tLN:248956422\n", encoding="utf-8")
    real_is_file = Path.is_file

    def denied(self: Path, *args: Any, **kwargs: Any) -> bool:
        if self == dict_path:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", denied)

    assert fasta_index_build(fasta) is None


@pytest.mark.skipif(os.name == "nt", reason="needs a FIFO")
@pytest.mark.parametrize(
    "with_fallback", [False, True], ids=["fifo-only", "regular-fallback"]
)
def test_2291_probe_never_opens_a_fifo_named_like_a_known_genome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_fallback: bool
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    fifo = library / REF_GENOME_FILENAMES["hg38"]
    os.mkfifo(fifo)
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    real_open = builtins.open

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, os.PathLike)) and Path(file) == fifo:
            raise AssertionError(f"preflight opened {file}, which would block")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    # Known filenames must still name regular files. A FIFO neither supplies
    # a reference nor masks a regular FASTA in the library's genomes folder.
    fallback = None
    if with_fallback:
        genomes = Path(reference_genomes_dir(library))
        genomes.mkdir()
        fallback = genomes / fifo.name
        fallback.write_bytes(gzip.compress(b">chr1\nACGT\n", mtime=0))
    assert resolve_metadata_reference(None, md5_sig=None).fasta == fallback


def test_2291_probe_enumerates_at_most_one_entry_past_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = ReferenceProbe()
    for index in range(2 * probe.max_entries):
        (tmp_path / f"f{index:03d}.fa").touch()
    enumerated = 0
    real_scandir = os.scandir

    class CountingListing:
        def __init__(self, path: Any) -> None:
            self._listing = real_scandir(path)

        def __enter__(self) -> CountingListing:
            return self

        def __exit__(self, *exc: object) -> None:
            self._listing.close()

        def __iter__(self) -> CountingListing:
            return self

        def __next__(self) -> os.DirEntry[str]:
            nonlocal enumerated
            entry = next(self._listing)
            enumerated += 1
            return entry

    monkeypatch.setattr(os, "scandir", CountingListing)

    with pytest.raises(ReferenceProbeLimit) as limit:
        reference_fasta_candidates(tmp_path, probe=probe)

    assert limit.value.path == tmp_path
    assert enumerated == probe.max_entries + 1


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")
def test_2291_probe_reads_no_sample_facts_through_a_link_outside_the_allowed_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    inputs = allowed / "in"
    inputs.mkdir(parents=True)
    library = allowed / "reference"
    library.mkdir()
    (library / REF_GENOME_FILENAMES["hg38"]).write_text(
        ">chr1\nACGT\n", encoding="utf-8"
    )
    bam = inputs / "sample.bam"
    bam.touch()
    outside = tmp_path / "outside.toml"
    outside.write_text('schema = "wgsextract.sample/1"\n', encoding="utf-8")
    link = inputs / WORKSPACE_FILE
    link.symlink_to(outside)
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    real_open = builtins.open

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, os.PathLike)) and Path(file).resolve() == outside:
            raise AssertionError(f"preflight read {file} outside the allowed folders")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    reference = local_reference(
        None,
        bam,
        "@SQ\tSN:chr1\tLN:248956422\n",
        PathGuard([allowed]),
        operation="call/all",
    )

    # A command would read the linked facts, so the FASTA stays unconfirmed.
    assert reference.fasta is None
    assert reference.unconfirmed == link
    assert "Sample facts file" in unconfirmed_message(link)


def test_2291_matching_fai_lengths_with_an_oversized_dict_stay_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lengths = {"chr1": 248956422, "chrY": 57227415}
    library = tmp_path / "reference"
    library.mkdir()
    fasta = library / REF_GENOME_FILENAMES["hg38"]
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    Path(f"{fasta}.fai").write_text(
        "".join(f"{name}\t{length}\t6\t60\t61\n" for name, length in lengths.items()),
        encoding="utf-8",
    )
    dict_path = Path(reference_dict_path(fasta))
    dict_path.write_text("@HD\tVN:1.0\n", encoding="utf-8")
    os.truncate(dict_path, MAX_INDEX_BYTES + 1)
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    header = "".join(
        f"@SQ\tSN:{name}\tLN:{length}\tM5:{'a' * 32}\n"
        for name, length in lengths.items()
    )

    # Its .dict's M5s can't be checked, so the lengths alone confirm nothing.
    for specified in (None, fasta):
        reference = local_reference(
            specified,
            tmp_path / "sample.bam",
            header,
            PathGuard([tmp_path]),
            operation="call/all",
        )
        assert reference == ProbedReference(None, {}, [], dict_path)
    # Nor for an explicit CRAM --ref: preflight_yfull checks only a null FASTA.
    source = y_mt_reference(fasta, header, PathGuard([tmp_path]), cram=True)
    assert source.cram_source(header) == ProbedReference(None, {}, [], dict_path)


@needs_tools("bcftools")
def test_2291_microarray_preflight_selects_a_chry_vcf_fasta_by_its_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    default = library / REF_GENOME_FILENAMES["hg19"]
    custom = library / "custom_y.fa"
    for fasta, lengths in (
        (default, {"chr1": 249250621, "chrY": 59373566}),
        (custom, {"chrY": 57227415}),
    ):
        fasta.write_text(">chrY\nACGT\n", encoding="utf-8")
        Path(f"{fasta}.fai").write_text(
            "".join(
                f"{name}\t{length}\t6\t60\t61\n" for name, length in lengths.items()
            ),
            encoding="utf-8",
        )
    vcf = tmp_path / "y.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=57227415>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrY\t2781480\t.\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    probe = probe_vcf_header(vcf)
    assert probe is not None and probe.text

    # microarray's worker passes the VCF's signature, so it selects the custom FASTA.
    worker = ReferenceLibrary(None, calculate_bam_md5(vcf, None), input_path=vcf).fasta
    preflight = local_reference(
        None,
        vcf,
        probe.text,
        PathGuard([tmp_path]),
        operation="microarray/make",
        alignment=False,
    )

    assert worker == str(custom)
    assert preflight.fasta == custom


@needs_tools("bcftools")
def test_2291_a_vcf_whose_build_needs_its_records_flags_the_guessed_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    genomes = Path(reference_genomes_dir(library))
    genomes.mkdir(parents=True)
    library.mkdir(exist_ok=True)
    for fasta, chr1 in (
        (library / REF_GENOME_FILENAMES["hs38"], 248956422),
        (genomes / REF_GENOME_FILENAMES["hg19"], 249250621),
    ):
        fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
        Path(f"{fasta}.fai").write_text(f"chr1\t{chr1}\t6\t60\t61\n", encoding="utf-8")
    # No ##contig or ##reference line: only a record past GRCh38's chr1 says hg19.
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t249000000\t.\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    probe = probe_vcf_header(vcf)
    assert probe is not None and probe.text

    worker = ReferenceLibrary(None, None, input_path=vcf).fasta
    preflight = local_reference(
        None,
        vcf,
        probe.text,
        PathGuard([tmp_path]),
        operation="lineage/y",
        alignment=False,
    )

    # Preflight checks its guess, flagged: the records swap it for hg19.
    assert worker == str(genomes / REF_GENOME_FILENAMES["hg19"])
    assert preflight == ProbedReference(
        library / REF_GENOME_FILENAMES["hs38"],
        {"chr1": 248956422},
        [],
        needs_records=vcf,
    )
    assert "needs the VCF's records" in unconfirmed_message(vcf)


def test_2291_base_args_preflight_ignores_a_fasta_only_beside_the_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    inputs = tmp_path / "in"
    inputs.mkdir()
    lengths = {"chr1": 248956422, "chrY": 57227415}
    beside = inputs / "shipped.fa"
    beside.write_text(">chr1\nACGT\n", encoding="utf-8")
    Path(f"{beside}.fai").write_text(
        "".join(f"{name}\t{length}\t6\t60\t61\n" for name, length in lengths.items()),
        encoding="utf-8",
    )
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    bam = inputs / "sample.bam"
    header = "".join(f"@SQ\tSN:{n}\tLN:{ln}\n" for n, ln in lengths.items())
    guard = PathGuard([tmp_path])

    # A command's ReferenceLibrary searches beside its input; base_args()
    # (reads/convert's -T) doesn't, so it finds no FASTA.
    caller = local_reference(None, bam, header, guard, operation="call/all")
    to_cram = local_reference(None, bam, header, guard, operation="reads/convert")

    assert caller.fasta == beside
    assert to_cram == ProbedReference(None, {}, [])


def _admission_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fastas: dict[str, str]
) -> tuple[Path, Path]:
    """A BAM and a library whose genomes folder holds ``fastas`` (name:
    local, online or oversized, the state of its matching .fai) and 300 other
    files; the online-only FASTAs are Windows placeholders."""
    lengths = {"chr1": 248956422, "chrY": 57227415}
    library = tmp_path / "reference"
    genomes = Path(reference_genomes_dir(library))
    genomes.mkdir(parents=True)
    library.mkdir(exist_ok=True)
    for index in range(300):
        (genomes / f"f{index:03d}.txt").touch()
    offline: set[tuple[int, int]] = set()
    for name, state in fastas.items():
        fasta = genomes / name
        fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
        fai = Path(f"{fasta}.fai")
        fai.write_text(
            "".join(f"{n}\t{ln}\t6\t60\t61\n" for n, ln in lengths.items()),
            encoding="utf-8",
        )
        if state == "oversized":
            os.truncate(fai, MAX_INDEX_BYTES + 1)
        elif state == "online":
            offline.add((fasta.stat().st_dev, fasta.stat().st_ino))
    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: (
            stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) in offline
        ),
    )
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    header = ["@HD\tVN:1.6", *(f"@SQ\tSN:{n}\tLN:{ln}" for n, ln in lengths.items())]
    return Path(sam_to_bam(header, tmp_path / "sample.bam")), genomes


def _submission(
    tmp_path: Path, sample: Path, operation: str = "reads/convert", **values: str
) -> Submission:
    extra = (
        {"to": "cram"} if operation == "reads/convert" and "to" not in values else {}
    )
    return prepare_submission(
        operations()[operation],
        {"input": str(sample), "outdir": str(tmp_path / "out"), **extra, **values},
        PathGuard([tmp_path]),
        allowed=[str(tmp_path)],
        network=None,
        allow_large_download=False,
        rerun=False,
        default_outdir=None,
    )


def _admit(tmp_path: Path, bam: Path, *, allow_online_only: bool = False) -> None:
    _submission(tmp_path, bam).require_admissible(allow_online_only=allow_online_only)


@needs_tools("samtools")
def test_2291_admission_names_an_online_only_fasta_in_a_crowded_genomes_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam, _ = _admission_library(tmp_path, monkeypatch, {"hs38.fa.gz": "online"})

    with pytest.raises(RequestError) as refused:
        _admit(tmp_path, bam)

    assert (refused.value.status, refused.value.code) == (409, "file_online_only")
    assert "hs38.fa.gz" in str(refused.value)


@needs_tools("samtools")
def test_2291_an_unconfirmed_reference_names_every_online_only_fasta_it_may_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam, genomes = _admission_library(
        tmp_path, monkeypatch, {"a.fa": "oversized", "b.fa": "online"}
    )

    # The estimate warns before submission, and the GUI's consent dialog
    # handles the 409 that names the file.
    submission = _submission(tmp_path, bam)
    diagnostics = inspect_submission(
        "reads/convert", submission, PathGuard([tmp_path])
    ).diagnostics
    assert {(row["code"], row["field"], row.get("path")) for row in diagnostics} >= {
        ("input_online_only", "ref", str(genomes / "b.fa"))
    }
    with pytest.raises(RequestError) as refused:
        submission.require_admissible()
    assert (refused.value.status, refused.value.code) == (409, "file_online_only")
    assert "b.fa" in str(refused.value)
    submission.require_admissible(
        allow_online_only=True, online_only_digest=submission.online_only_digest
    )
    # Nothing it may select is online-only: nothing to disclose.
    (genomes / "b.fa").unlink()
    _admit(tmp_path, bam)


@needs_tools("samtools")
def test_2291_admission_refuses_when_an_input_manifest_hides_the_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bam, _ = _admission_library(
        tmp_path, monkeypatch, {"a.fa": "oversized", "b.fa": "local"}
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    os.truncate(manifest, MAX_INDEX_BYTES + 1)

    # It may name any file, so its online-only files can't be named either.
    submission = _submission(tmp_path, bam)
    diagnostics = inspect_submission(
        "reads/convert", submission, PathGuard([tmp_path])
    ).diagnostics
    assert ("reference_unconfirmed", "warning", str(manifest)) in {
        (row["code"], row["severity"], row.get("path")) for row in diagnostics
    }
    with pytest.raises(RequestError) as refused:
        submission.require_admissible()
    assert (refused.value.status, refused.value.code) == (409, "reference_unconfirmed")
    assert "manifest.json" in str(refused.value)
    submission.require_admissible(
        allow_online_only=True, online_only_digest=submission.online_only_digest
    )


@needs_tools("bcftools", "samtools")
def test_2291_y_private_discloses_no_fasta_for_a_vcf_it_reads_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, genomes = _admission_library(tmp_path, monkeypatch, {"hs38.fa": "online"})
    vcf = tmp_path / "y.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=57227415>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrY\t2781480\t.\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )

    # lineage/y selects the library's FASTA for it; y-private never does.
    assert ("ref", genomes / "hs38.fa") in _submission(
        tmp_path, vcf, "lineage/y"
    ).online_only_fields
    _submission(tmp_path, vcf, "lineage/y-private").require_admissible()


def test_2291_an_os_error_without_a_filename_leaves_the_reference_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    monkeypatch.setitem(config.settings, "reference_library", str(library))

    def unlistable(*args: Any, **kwargs: Any) -> str:
        raise OSError("no filename")

    monkeypatch.setattr(resolver, "default_reference_fasta", unlistable)

    # Never "confirmed, no FASTA": the library root stands in for the file.
    assert resolve_metadata_reference(None, md5_sig=None) == ReferenceSelection(
        None, library
    )


def _default_library_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lengths: dict[str, int]
) -> Path:
    """An online-only FASTA with a local .fai of ``lengths`` in the built-in
    default library, with no reference_library configured."""
    default = tmp_path / "share" / "reference"
    default.mkdir(parents=True)
    fasta = default / "custom.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    Path(f"{fasta}.fai").write_text(
        "".join(f"{name}\t{length}\t6\t60\t61\n" for name, length in lengths.items()),
        encoding="utf-8",
    )
    offline = (fasta.stat().st_dev, fasta.stat().st_ino)
    monkeypatch.setattr(runtime, "shared_data_root", lambda: tmp_path / "share")
    monkeypatch.delitem(config.settings, "reference_library", raising=False)
    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: (
            stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == offline
        ),
    )
    return fasta


@needs_tools("samtools")
def test_2291_realign_discloses_the_default_library_fasta_decoding_its_cram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cram, _ = _realign_cram(tmp_path)
    fasta = _default_library_fasta(tmp_path, monkeypatch, {"chr1": 100})

    # Unconfigured, realign still decodes the CRAM with the default library's
    # FASTA; readiness checks it and admission names it.
    job = SimpleNamespace(input=str(cram), input_ref=None, ref=None)
    assert _input_cram_reference(job) == ["-T", str(fasta)]  # type: ignore[arg-type]
    header = read_cram_header(cram)
    assert header
    readiness = realign_source_reference(None, None, header, PathGuard([tmp_path]))
    assert readiness.fasta == fasta
    submission = _submission(tmp_path, cram, "reads/realign")
    assert ("input_ref", fasta) in submission.online_only_fields
    diagnostics = inspect_submission(
        "reads/realign", submission, PathGuard([tmp_path])
    ).diagnostics
    assert "reference_unconfirmed" not in {row["code"] for row in diagnostics}
    with pytest.raises(RequestError) as refused:
        submission.require_admissible()
    assert (refused.value.status, refused.value.code) == (409, "file_online_only")


def _realign_cram(tmp_path: Path) -> tuple[Path, Path]:
    """A CRAM of one 100 bp chr1, which samtools encodes with its M5, and the
    FASTA (indexed, no .dict) it was encoded with."""
    encoder = tmp_path / "encoder"
    encoder.mkdir()
    source = encoder / "source.fa"
    source.write_text(">chr1\n" + "ACGT" * 25 + "\n", encoding="utf-8")
    run_command(["samtools", "faidx", str(source)])
    bam = sam_to_bam(["@HD\tVN:1.6", "@SQ\tSN:chr1\tLN:100"], tmp_path / "reads.bam")
    cram = tmp_path / "reads.cram"
    run_command(["samtools", "view", "-C", "-T", str(source), "-o", str(cram), bam])
    return cram, source


@needs_tools("samtools")
@pytest.mark.parametrize(
    ("chr1", "extra", "with_dict"),
    [
        # hs38DH beside a no-alt CRAM: the CRAM's contigs, then decoys.
        pytest.param("ACGT", ">chrUn_decoy\nACGT\n", False, id="superset"),
        pytest.param("ACGT", ">chrUn_decoy\nACGT\n", True, id="superset-dict"),
        # The same name and length, another sequence: only the M5 differs.
        pytest.param("TTTT", "", True, id="m5"),
    ],
)
def test_2291_realign_discloses_the_library_fasta_when_its_ref_does_not_encode_the_cram(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chr1: str,
    extra: str,
    with_dict: bool,
) -> None:
    cram, _ = _realign_cram(tmp_path)
    fasta = _default_library_fasta(tmp_path, monkeypatch, {"chr1": 100})
    target = tmp_path / "target.fa"
    target.write_text(f">chr1\n{chr1 * 25}\n{extra}", encoding="utf-8")
    run_command(["samtools", "faidx", str(target)])
    if with_dict:
        run_command(
            ["samtools", "dict", "-o", reference_dict_path(target), str(target)]
        )

    # The worker rejects --ref and decodes with the library's FASTA, so
    # readiness checks that FASTA and admission names it.
    job = SimpleNamespace(input=str(cram), input_ref=None, ref=str(target))
    assert _input_cram_reference(job) == ["-T", str(fasta)]  # type: ignore[arg-type]
    header = read_cram_header(cram)
    assert header
    readiness = realign_source_reference(None, target, header, PathGuard([tmp_path]))
    assert readiness.fasta == fasta
    submission = _submission(tmp_path, cram, "reads/realign", ref=str(target))
    assert ("input_ref", fasta) in submission.online_only_fields


@needs_tools("samtools")
@pytest.mark.parametrize(
    "with_fai",
    [
        pytest.param(True, id="with-fai"),
        pytest.param(False, id="without-fai"),
    ],
)
def test_2291_realign_warns_and_discloses_both_fastas_when_its_ref_has_no_dict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_fai: bool
) -> None:
    cram, source = _realign_cram(tmp_path)
    if not with_fai:
        Path(f"{source}.fai").unlink()
    header = read_cram_header(cram)
    assert header
    assert "\tM5:" in header
    fasta = _default_library_fasta(tmp_path, monkeypatch, {"chr1": 100})

    # The worker decodes with --ref via samtools dict, even without a .fai.
    job = SimpleNamespace(input=str(cram), input_ref=None, ref=str(source))
    assert _input_cram_reference(job) == ["-T", str(source)]  # type: ignore[arg-type]

    offline = {(path.stat().st_dev, path.stat().st_ino) for path in (fasta, source)}
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: (
            stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) in offline
        ),
    )

    # Only the M5s the worker computes from --ref tell whether it encodes the
    # CRAM: readiness warns, and admission names --ref and the library FASTA.
    readiness = realign_source_reference(None, source, header, PathGuard([tmp_path]))
    assert readiness.fasta == source
    assert readiness.needs_checksums == Path(reference_dict_path(source))
    submission = _submission(tmp_path, cram, "reads/realign", ref=str(source))
    assert {("ref", source), ("input_ref", fasta)} <= set(submission.online_only_fields)
    diagnostics = inspect_submission(
        "reads/realign", submission, PathGuard([tmp_path])
    ).diagnostics
    unconfirmed = [row for row in diagnostics if row["code"] == "reference_unconfirmed"]
    assert [row["severity"] for row in unconfirmed] == ["warning"]


@needs_tools("samtools")
def test_2291_realign_rejects_ref_with_malformed_dict_row_when_fai_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = _default_library_fasta(tmp_path, monkeypatch, {"chr1": 100})
    target = tmp_path / "target.fa"
    target.write_text(">chr1\n" + "ACGT" * 25 + "\n", encoding="utf-8")
    Path(reference_dict_path(target)).write_text(
        "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:100\n@SQ\tSN:chr2\n", encoding="utf-8"
    )
    header = "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:100\n"
    bam = sam_to_bam(header.splitlines(), tmp_path / "no_m5.bam")

    # Without a .fai, the worker compares against every .dict row (including
    # malformed ones) and rejects --ref even without M5s; preflight must not
    # take the .fai early True and falls back to the library FASTA.
    assert not cram_encoded_with(target, bam)
    readiness = realign_source_reference(None, target, header, PathGuard([tmp_path]))
    assert readiness.fasta == fasta
    assert readiness.needs_checksums is None


@needs_tools("bcftools")
def test_2291_variantqc_discloses_the_default_library_fasta_it_passes_as_r(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lengths = {"chr1": 248956422, "chrY": 57227415}
    fasta = _default_library_fasta(tmp_path, monkeypatch, lengths)
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(f"##contig=<ID={n},length={ln}>\n" for n, ln in lengths.items())
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "chr1\t1000\t.\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )

    # run_variantqc's ReferenceLibrary(ref or resolve_reference_library(), ...).
    worker = ReferenceLibrary(
        resolve_reference_library(), calculate_bam_md5(vcf, None), input_path=vcf
    )
    assert worker.fasta == str(fasta)
    submission = _submission(tmp_path, vcf, "qc/vcf", engine="variantqc")
    assert ("ref", fasta) in submission.online_only_fields


@needs_tools("bcftools")
def test_2291_admission_names_the_fasta_a_buildless_vcfs_records_may_select(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    genomes = Path(reference_genomes_dir(library))
    genomes.mkdir(parents=True)
    library.mkdir(exist_ok=True)
    guess = library / REF_GENOME_FILENAMES["hs38"]
    hg19 = genomes / REF_GENOME_FILENAMES["hg19"]
    for fasta, chr1 in ((guess, 248956422), (hg19, 249250621)):
        fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
        Path(f"{fasta}.fai").write_text(f"chr1\t{chr1}\t6\t60\t61\n", encoding="utf-8")
    offline = (hg19.stat().st_dev, hg19.stat().st_ino)
    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: (
            stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == offline
        ),
    )
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t249000000\t.\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )

    # Preflight guesses hs38; the records past GRCh38's chr1 select hg19.
    assert ("ref", hg19) in _submission(tmp_path, vcf, "lineage/y").online_only_fields
