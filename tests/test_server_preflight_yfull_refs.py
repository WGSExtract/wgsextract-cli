"""Server preflight and reference-lookup tests for ``extract/y-mt-extract`` (YFull T2T)."""

from __future__ import annotations

import builtins
import gzip
import os
import random
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools, run_wgsextract, sam_to_bam, write_fasta
from tests.server_helpers import _serve
from tests.test_server_contracts import validate
from wgsextract_cli.commands import _extract_yfull
from wgsextract_cli.commands._extract_helpers import base_args
from wgsextract_cli.core import config, yfull_realign
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.operations import PathGuard
from wgsextract_cli.server.reference_probe import (
    read_bounded_fai_lengths,
    t2t_diagnostics,
)

CONTIGS = ("chr1", "chrY", "chrM")
OLD = {"chr1": "1", "chrY": "Y", "chrM": "MT"}
_METADATA_LIMIT = 8 << 20


def _names(bam: Path | str) -> set[str]:
    out = run_command(["samtools", "view", str(bam)], capture_output=True).stdout
    return {line.split("\t")[0] for line in out.splitlines()}


def _write_bgzf_fasta(plain: Path, dest_gz: Path) -> Path:
    with dest_gz.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
    run_command(["samtools", "faidx", str(dest_gz)])
    run_command(["samtools", "dict", str(dest_gz), "-o", reference_dict_path(dest_gz)])
    return dest_gz


@contextmanager
def _forbid_open(monkeypatch: pytest.MonkeyPatch, forbidden: Path) -> Iterator[None]:
    """Fail if Python opens ``forbidden`` via ``Path.open`` or ``open``."""
    target = os.path.normcase(os.path.abspath(forbidden))
    real_path_open = Path.open
    real_builtin_open = builtins.open

    def _check(candidate: Any) -> None:
        if (
            isinstance(candidate, (str, os.PathLike))
            and os.path.normcase(os.path.abspath(candidate)) == target
        ):
            raise AssertionError(f"oversized index was opened: {candidate}")

    def guarded_path_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        _check(self)
        return real_path_open(self, *args, **kwargs)

    def guarded_builtin_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        _check(file)
        return real_builtin_open(file, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", guarded_path_open)
        scoped.setattr(builtins, "open", guarded_builtin_open)
        yield


def _bind_default_library(ref_lib: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "wgsextract_cli.server.reference_probe.resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )
    monkeypatch.setattr(
        _extract_yfull,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )


def _setup_custom_t2t_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, seed: int
) -> tuple[Path, Path, Path, str]:
    """Create an empty default library, a custom library with source.fa + T2T, and a paired BAM."""
    default_lib = tmp_path / "default_lib"
    (default_lib / "genomes").mkdir(parents=True)
    _bind_default_library(default_lib, monkeypatch)

    custom_lib = tmp_path / "custom_lib"
    custom_genomes = custom_lib / "genomes"
    custom_genomes.mkdir(parents=True)

    rng = random.Random(seed)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    source_fasta = write_fasta(
        custom_genomes / "source.fa", {OLD[c]: seqs[c] for c in CONTIGS}
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )
    t2t_gz = _write_bgzf_fasta(
        write_fasta(tmp_path / "chm13v2.0.fa", seqs),
        custom_genomes / "chm13v2.0.fa.gz",
    )

    lines = ["@HD\tVN:1.6\tSO:coordinate"] + [
        f"@SQ\tSN:{OLD[c]}\tLN:3000" for c in CONTIGS
    ]
    for contig in CONTIGS:
        genome = seqs[contig]
        for i, start in enumerate(range(100, 1500, 300)):
            mate = start + 200
            name = f"{contig}_{i}"
            lines += [
                f"{name}\t99\t{OLD[contig]}\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}",
                f"{name}\t147\t{OLD[contig]}\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}",
            ]
    (tmp_path / "src").mkdir()
    sample = sam_to_bam(lines, tmp_path / "src" / "old.bam")
    run_wgsextract("sample", "set", "--input", sample, "--sex", "Male")
    return custom_lib, source_fasta, t2t_gz, sample


@needs_tools("bwa", "samtools", "bgzip")
def test_2188_yfull_t2t_preflight_requires_t2t_reference_and_offers_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YFull T2T preflight refuses to silently use another build and offers T2Tv20 download."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    # Install a GRCh38 FASTA to prove preflight does not silently accept another build.
    other_fasta = genomes / "hs38.fa"
    other_fasta.write_text(">chr1\n" + "A" * 100 + "\n", encoding="utf-8")
    _bind_default_library(ref_lib, monkeypatch)

    grch38_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_hg38.bam",
    )
    t2t_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248387328",
            "@SQ\tSN:chrY\tLN:62460029",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_t2t.bam",
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # GRCh38 BAM with t2t=True and no T2T installed -> blocked with T2Tv20 download repair.
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "ref": str(other_fasta),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not report["ready"], report
        validate(report, "Estimate")
        errors = [
            d for d in report["diagnostics"] if d["code"] == "reference_unconfirmed"
        ]
        assert len(errors) == 1
        assert errors[0]["severity"] == "error"
        assert errors[0]["repair"] == {
            "op": "ref/library",
            "path": str(grch38_bam),
            "params": {"install": "T2Tv20"},
            "requires_consent": True,
        }

        # Already-T2T BAM with t2t=True does not require T2T FASTA to realign.
        status, t2t_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(t2t_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and t2t_report["ready"], t2t_report

        # Installing T2T CHM13 v2.0 with .fai/.gzi but no .dict blocks preflight.
        plain_t2t = tmp_path / "chm13v2.0.fa"
        plain_t2t.write_text(">chrY\n" + "A" * 100 + "\n", encoding="utf-8")
        t2t_gz = genomes / "chm13v2.0.fa.gz"
        with t2t_gz.open("wb") as out_fh:
            run_command(["bgzip", "-c", str(plain_t2t)], stdout=out_fh)
        run_command(["samtools", "faidx", str(t2t_gz)])
        status, missing_dict_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not missing_dict_report["ready"], missing_dict_report
        assert any(
            d["code"] == "reference_metadata_unavailable"
            and "chm13v2.0.dict" in d["message"]
            for d in missing_dict_report["diagnostics"]
        ), missing_dict_report

        # Adding the sequence dictionary makes GRCh38 BAM preflight ready.
        Path(reference_dict_path(t2t_gz)).write_text(
            "@HD\tVN:1.6\n@SQ\tSN:chrY\tLN:100\n", encoding="utf-8"
        )
        status, ready_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and ready_report["ready"], ready_report


@needs_tools("bwa", "samtools", "bgzip")
def test_2188_yfull_t2t_custom_ref_library_dir_shared_between_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When T2T is only in a reference-library dir passed via ref, preflight and execution both find it."""
    custom_lib, source_fasta, _t2t_gz, sample = _setup_custom_t2t_sample(
        tmp_path, monkeypatch, seed=7
    )
    custom_genomes = custom_lib / "genomes"

    # Confirm base_args() resolves custom_lib to source.fa (a file, not the library dir).
    resolved = base_args(
        sample,
        ref=custom_lib,
        outdir=tmp_path / "out_check",
        threads=2,
        memory=None,
    )
    assert resolved.ref == str(source_fasta)

    # Preflight fails without --ref (default_lib has no T2T) and passes with --ref custom_lib.
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, without_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {"input": str(sample), "outdir": str(tmp_path), "t2t": True},
            },
        )
        assert status == 200 and not without_ref["ready"], without_ref

        status, with_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(sample),
                    "ref": str(custom_lib),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and with_ref["ready"], with_ref

    out = tmp_path / "out_with_source"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        str(custom_lib),
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "old_Y_MT_T2T.bam"
    assert final.is_file()
    assert {n.split("_")[0] for n in _names(final)} == {"chrY", "chrM"}

    for sidecar in custom_genomes.glob("source.*"):
        sidecar.unlink()
    out_only_t2t = tmp_path / "out_only_t2t"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        str(custom_lib),
        "--outdir",
        str(out_only_t2t),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_only_t2t / "old_Y_MT_T2T.bam").is_file()


@needs_tools("samtools", "bgzip")
def test_2188_yfull_t2t_preflight_blocks_plain_gzip_and_unreadable_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plain-gzip or unreadable chm13v2.0.fa.gz blocks YFull T2T preflight instead of passing."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    _bind_default_library(ref_lib, monkeypatch)

    grch38_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "sample_hg38.bam",
    )
    t2t_gz = genomes / "chm13v2.0.fa.gz"
    t2t_gz.write_bytes(gzip.compress(b">chrY\n" + b"A" * 100 + b"\n"))

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, plain_gz_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not plain_gz_report["ready"], plain_gz_report
        validate(plain_gz_report, "Estimate")
        errors = [
            d
            for d in plain_gz_report["diagnostics"]
            if d["code"] == "reference_metadata_unavailable"
        ]
        assert len(errors) == 1
        assert errors[0]["severity"] == "error"
        assert errors[0]["path"] == str(t2t_gz)
        assert "BGZF" in errors[0]["message"]
        assert "repair" not in errors[0] and "repair_op" not in errors[0]

        plain_t2t = tmp_path / "chm13v2.0.fa"
        plain_t2t.write_text(">chrY\n" + "A" * 100 + "\n", encoding="utf-8")
        _write_bgzf_fasta(plain_t2t, t2t_gz)

        def _unreadable(_path: str) -> bool:
            raise WGSExtractError("permission denied")

        monkeypatch.setattr(
            "wgsextract_cli.server.repair_hints.is_bgzf",
            _unreadable,
        )
        status, unreadable_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(grch38_bam),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not unreadable_report["ready"], unreadable_report
        validate(unreadable_report, "Estimate")
        unreadable_errors = [
            d
            for d in unreadable_report["diagnostics"]
            if d["code"] == "reference_metadata_unavailable"
        ]
        assert len(unreadable_errors) == 1
        assert unreadable_errors[0]["severity"] == "error"
        assert unreadable_errors[0]["path"] == str(t2t_gz)
        assert "repair" not in unreadable_errors[0]


@needs_tools("bwa", "samtools", "bgzip")
def test_2188_yfull_t2t_tilde_ref_library_expanded_in_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--ref '~/custom_lib' expands '~' before permission and directory checks in preflight and execution."""
    for env_var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(env_var, str(tmp_path))

    custom_lib, _source_fasta, t2t_gz, sample = _setup_custom_t2t_sample(
        tmp_path, monkeypatch, seed=11
    )
    custom_genomes = custom_lib / "genomes"

    assert _extract_yfull.find_t2t_reference(Path("~/custom_lib")) == t2t_gz
    assert _extract_yfull.t2t_reference("~/custom_lib") == str(t2t_gz)
    allowed_guard = PathGuard([tmp_path])
    assert (
        t2t_diagnostics(Path(sample), Path("~/custom_lib"), allowed_guard, set()) == []
    )

    other_root = tmp_path / "other_root"
    other_root.mkdir()
    denied_guard = PathGuard([other_root])
    assert (
        _extract_yfull.find_t2t_reference(
            Path("~/custom_lib"), allowed=denied_guard.allows
        )
        is None
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(sample),
                    "ref": "~/custom_lib",
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and report["ready"], report

    out_with_source = tmp_path / "out_tilde_with_source"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        "~/custom_lib",
        "--outdir",
        str(out_with_source),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_with_source / "old_Y_MT_T2T.bam").is_file()

    for sidecar in custom_genomes.glob("source.*"):
        sidecar.unlink()
    out_only_t2t = tmp_path / "out_tilde_only_t2t"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        sample,
        "--ref",
        "~/custom_lib",
        "--outdir",
        str(out_only_t2t),
        "--t2t",
        "--threads",
        "2",
    )
    assert (out_only_t2t / "old_Y_MT_T2T.bam").is_file()


def _subset_y_mt_cram(
    tmp_path: Path, seqs: dict[str, str], source_fasta: Path, name: str = "subset.cram"
) -> Path:
    """Build a Y/MT-only CRAM whose @SQ is a strict subset of ``source_fasta``."""
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chrY\tLN:{len(seqs['chrY'])}",
        f"@SQ\tSN:chrM\tLN:{len(seqs['chrM'])}",
        "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
    ]
    for contig in ("chrY", "chrM"):
        genome = seqs[contig]
        for i, start in enumerate(range(100, 1500, 300)):
            mate = start + 200
            qname = f"{contig}_{i}"
            lines += [
                f"{qname}\t99\t{contig}\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
                f"{genome[start : start + 100]}\t{'I' * 100}\tRG:Z:rg1",
                f"{qname}\t147\t{contig}\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
                f"{genome[mate : mate + 100]}\t{'I' * 100}\tRG:Z:rg1",
            ]
    bam = sam_to_bam(lines, tmp_path / f"{Path(name).stem}.bam")
    cram = tmp_path / name
    run_command(
        ["samtools", "view", "-C", "-T", str(source_fasta), "-o", str(cram), bam]
    )
    run_command(["samtools", "index", str(cram)])
    return cram


@needs_tools("bwa", "samtools", "bgzip")
def test_2228_yfull_subset_cram_with_library_reference_passes_preflight_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Y/MT-only subset CRAM decoded by a full library FASTA passes preflight, deps ready, and execution."""
    ref_lib = tmp_path / "ref_lib"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)

    rng = random.Random(2228)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    hs38_plain = write_fasta(tmp_path / "hs38.fa", seqs)
    hs38_gz = _write_bgzf_fasta(hs38_plain, genomes / "hs38.fa.gz")

    t2t_seqs = {**seqs, "chrY": seqs["chrY"] + "A" * 200}
    t2t_plain = write_fasta(tmp_path / "chm13v2.0.fa", t2t_seqs)
    _write_bgzf_fasta(t2t_plain, genomes / "chm13v2.0.fa.gz")

    work = tmp_path / "work"
    work.mkdir()
    subset_cram = _subset_y_mt_cram(work, seqs, hs38_gz)
    run_wgsextract("sample", "set", "--input", str(subset_cram), "--sex", "Male")

    _bind_default_library(ref_lib, monkeypatch)
    monkeypatch.setitem(config.settings, "reference_library", str(ref_lib))

    assert yfull_realign.yfull_realign_mappers(subset_cram, ref=ref_lib) == ("bwa",)
    assert yfull_realign.yfull_realign_mappers(subset_cram) == ("bwa",)

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for extra in ({"ref": str(ref_lib)}, {}):
            for route in ("/estimate", "/estimate?check_dependencies=1"):
                status, report = client.request(
                    "POST",
                    route,
                    {
                        "op": "extract/y-mt-extract",
                        "params": {
                            "input": str(subset_cram),
                            "outdir": str(work),
                            "t2t": True,
                            **extra,
                        },
                    },
                )
                assert status == 200 and report["ready"], (extra, route, report)
                validate(report, "Estimate")
                assert not any(
                    d["code"] == "reference_unconfirmed" for d in report["diagnostics"]
                ), report

    out = tmp_path / "out_subset"
    run_wgsextract(
        "extract",
        "y-mt-extract",
        "--input",
        str(subset_cram),
        "--ref",
        str(ref_lib),
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "subset_Y_MT_T2T.bam"
    assert final.is_file()
    assert {n.split("_")[0] for n in _names(final)} == {"chrY", "chrM"}


@needs_tools("bwa", "samtools", "bgzip")
def test_2228_yfull_subset_cram_unsuitable_library_references_still_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unsuitable library FASTAs (wrong build, wrong M5, missing contig, or clashing default) still block."""
    rng = random.Random(2229)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    source_fa = write_fasta(tmp_path / "src.fa", seqs)
    run_command(["samtools", "faidx", str(source_fa)])

    work = tmp_path / "work"
    work.mkdir()
    subset_cram = _subset_y_mt_cram(work, seqs, source_fa)

    # CRAM with an extra contig missing from the library FASTA.
    extra_fa = write_fasta(
        tmp_path / "extra_src.fa", {**seqs, "chrUn_extra": "G" * 500}
    )
    run_command(["samtools", "faidx", str(extra_fa)])
    extra_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chrY\tLN:3000",
            "@SQ\tSN:chrM\tLN:3000",
            "@SQ\tSN:chrUn_extra\tLN:500",
        ],
        work / "extra.bam",
    )
    extra_cram = work / "extra.cram"
    run_command(
        [
            "samtools",
            "view",
            "-C",
            "-T",
            str(extra_fa),
            "-o",
            str(extra_cram),
            extra_bam,
        ]
    )
    run_command(["samtools", "index", str(extra_cram)])

    def _make_lib(name: str) -> Path:
        lib = tmp_path / name
        genomes = lib / "genomes"
        genomes.mkdir(parents=True)
        t2t_plain = write_fasta(
            tmp_path / f"{name}_t2t.fa", {**seqs, "chrY": seqs["chrY"] + "A" * 200}
        )
        _write_bgzf_fasta(t2t_plain, genomes / "chm13v2.0.fa.gz")
        return lib

    # 1. Library has only T2T (chrY length differs).
    only_t2t_lib = _make_lib("lib_only_t2t")

    # 2. Library hs38.fa.gz has matching lengths but different sequence content (M5 differs).
    wrong_m5_lib = _make_lib("lib_wrong_m5")
    wrong_seqs = {**seqs, "chrY": "T" * 3000}
    _write_bgzf_fasta(
        write_fasta(tmp_path / "wrong_m5.fa", wrong_seqs),
        wrong_m5_lib / "genomes" / "hs38.fa.gz",
    )

    # 3. Library hs38.fa.gz lacks chrUn_extra present in extra_cram.
    missing_contig_lib = _make_lib("lib_missing_contig")
    _write_bgzf_fasta(source_fa, missing_contig_lib / "genomes" / "hs38.fa.gz")

    # 4. Multi-build library where base_args() selects hg19.fa.gz before hs38.fa.gz and rejects it.
    multi_build_lib = _make_lib("lib_multi_build")
    hg19_seqs = {**seqs, "chrY": seqs["chrY"] + "C" * 100}
    _write_bgzf_fasta(
        write_fasta(tmp_path / "hg19.fa", hg19_seqs),
        multi_build_lib / "genomes" / "hg19.fa.gz",
    )
    _write_bgzf_fasta(source_fa, multi_build_lib / "genomes" / "hs38.fa.gz")

    # Confirm execution parity for case 4: base_args() drops the clashing hg19.fa.gz to None.
    assert (
        base_args(
            str(subset_cram),
            ref=multi_build_lib,
            outdir=tmp_path / "out_multi",
            threads=1,
            memory=None,
        ).ref
        is None
    )

    _bind_default_library(only_t2t_lib, monkeypatch)

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for label, cram, lib in (
            ("only_t2t", subset_cram, only_t2t_lib),
            ("wrong_m5", subset_cram, wrong_m5_lib),
            ("missing_contig", extra_cram, missing_contig_lib),
            ("multi_build_clashing_default", subset_cram, multi_build_lib),
        ):
            status, report = client.request(
                "POST",
                "/estimate",
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": str(cram),
                        "ref": str(lib),
                        "outdir": str(work),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not report["ready"], (label, report)
            assert any(
                d["code"] == "reference_unconfirmed" and d["severity"] == "error"
                for d in report["diagnostics"]
            ), (label, report)


@needs_tools("bwa", "samtools", "bgzip")
def test_2228_yfull_preflight_enforces_8mib_metadata_guard_on_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversized (>8 MiB) .fai indexes are refused by preflight without scanning to EOF."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    plain_t2t = tmp_path / "chm13v2.0.fa"
    plain_t2t.write_text(">chrY\n" + "A" * 200 + "\n", encoding="utf-8")
    _write_bgzf_fasta(plain_t2t, genomes / "chm13v2.0.fa.gz")
    _bind_default_library(ref_lib, monkeypatch)

    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrY\tLN:57227415",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "hg38.bam",
    )
    wrong_fasta = write_fasta(tmp_path / "wrong.fa", {"chr1": "A" * 500})
    run_command(["samtools", "faidx", str(wrong_fasta)])
    wrong_fai = Path(f"{wrong_fasta}.fai")

    guard = PathGuard([tmp_path])
    assert read_bounded_fai_lengths(wrong_fasta, guard) == ("ok", {"chr1": 500})

    with _serve(tmp_path, [tmp_path], network="off") as client:
        # Within 8 MiB: clashing .fai is inspected and blocks with reference_mismatch.
        status, small_report = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": bam,
                    "ref": str(wrong_fasta),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not small_report["ready"], small_report
        assert any(
            d["code"] == "reference_mismatch" for d in small_report["diagnostics"]
        )

        # Above 8 MiB: .fai is not opened and blocks with reference_metadata_unavailable
        # instead of silently reporting no clash.
        os.truncate(wrong_fai, _METADATA_LIMIT + 1)
        assert read_bounded_fai_lengths(wrong_fasta, guard) == ("uninspectable", {})
        with _forbid_open(monkeypatch, wrong_fai):
            status, huge_report = client.request(
                "POST",
                "/estimate",
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": bam,
                        "ref": str(wrong_fasta),
                        "outdir": str(tmp_path),
                        "t2t": True,
                    },
                },
            )
        assert status == 200 and not huge_report["ready"], huge_report
        validate(huge_report, "Estimate")
        assert any(
            d["code"] == "reference_metadata_unavailable"
            and d["severity"] == "error"
            and wrong_fai.name in d["message"]
            for d in huge_report["diagnostics"]
        ), huge_report
        assert not any(
            d["code"] == "reference_mismatch" for d in huge_report["diagnostics"]
        )

        # Subset CRAM with a library FASTA whose .fai exceeds 8 MiB (and no .dict) stays unconfirmed.
        rng = random.Random(2230)
        seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
        hs38_gz = _write_bgzf_fasta(
            write_fasta(tmp_path / "hs38_huge.fa", seqs), genomes / "hs38.fa.gz"
        )
        cram = _subset_y_mt_cram(tmp_path, seqs, hs38_gz, name="huge_fai_subset.cram")
        Path(reference_dict_path(hs38_gz)).unlink()
        os.truncate(Path(f"{hs38_gz}.fai"), _METADATA_LIMIT + 1)

        # deps ready (yfull_realign) and preflight both honor the 8 MiB guard without opening the .fai.
        hs38_fai = Path(f"{hs38_gz}.fai")
        monkeypatch.setitem(config.settings, "reference_library", str(ref_lib))
        with _forbid_open(monkeypatch, hs38_fai):
            assert yfull_realign.yfull_realign_mappers(cram, ref=ref_lib) == ("bwa",)
            status, cram_report = client.request(
                "POST",
                "/estimate",
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": str(cram),
                        "ref": str(ref_lib),
                        "outdir": str(tmp_path),
                        "t2t": True,
                    },
                },
            )
        assert status == 200 and not cram_report["ready"], cram_report
        assert any(
            d["code"] == "reference_unconfirmed"
            and d["severity"] == "error"
            and hs38_fai.name in d["message"]
            for d in cram_report["diagnostics"]
        ), cram_report


@needs_tools("bwa", "samtools", "bgzip")
def test_2228_yfull_subset_cram_blocks_when_only_default_library_has_source_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With neither --ref nor config reference_library set, preflight does not search the default library."""
    default_lib = tmp_path / "default_lib"
    genomes = default_lib / "genomes"
    genomes.mkdir(parents=True)

    rng = random.Random(2231)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    temp_src = write_fasta(tmp_path / "temp_src.fa", seqs)
    run_command(["samtools", "faidx", str(temp_src)])
    _write_bgzf_fasta(temp_src, genomes / "hs38.fa.gz")
    t2t_plain = write_fasta(
        tmp_path / "chm13v2.0.fa", {**seqs, "chrY": seqs["chrY"] + "A" * 200}
    )
    _write_bgzf_fasta(t2t_plain, genomes / "chm13v2.0.fa.gz")

    work = tmp_path / "work"
    work.mkdir()
    subset_cram = _subset_y_mt_cram(work, seqs, temp_src, name="moved_subset.cram")
    temp_src.unlink()
    Path(f"{temp_src}.fai").unlink()

    _bind_default_library(default_lib, monkeypatch)
    monkeypatch.delitem(config.settings, "reference_library", raising=False)

    # Execution parity: ReferenceLibrary(None, ...) has no root -> base_args selects no source FASTA.
    assert (
        base_args(
            str(subset_cram),
            ref=None,
            outdir=tmp_path / "out_unconfigured",
            threads=1,
            memory=None,
        ).ref
        is None
    )

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, blocked = client.request(
                "POST",
                route,
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": str(subset_cram),
                        "outdir": str(work),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not blocked["ready"], (route, blocked)
            assert any(
                d["code"] == "reference_unconfirmed" and d["severity"] == "error"
                for d in blocked["diagnostics"]
            ), (route, blocked)

        # Configuring reference_library aligns both execution and preflight to use default_lib.
        monkeypatch.setitem(config.settings, "reference_library", str(default_lib))
        assert base_args(
            str(subset_cram),
            ref=None,
            outdir=tmp_path / "out_configured",
            threads=1,
            memory=None,
        ).ref == str(genomes / "hs38.fa.gz")
        status, ready = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(subset_cram),
                    "outdir": str(work),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and ready["ready"], ready


@needs_tools("bwa", "samtools", "bgzip")
def test_2228_yfull_cram_first_signature_match_m5_mismatch_blocks_without_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When two indexed library FASTAs share SN/LN and the first mismatches M5, preflight blocks like execution."""
    lib = tmp_path / "lib"
    genomes = lib / "genomes"
    genomes.mkdir(parents=True)

    rng = random.Random(2232)
    right_seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    wrong_seqs = {**right_seqs, "chrY": "T" * 3000}

    wrong_gz = _write_bgzf_fasta(
        write_fasta(tmp_path / "a_wrong_m5.fa", wrong_seqs),
        genomes / "a_wrong_m5.fa.gz",
    )
    right_gz = _write_bgzf_fasta(
        write_fasta(tmp_path / "hs38.fa", right_seqs),
        genomes / "hs38.fa.gz",
    )
    t2t_plain = write_fasta(
        tmp_path / "chm13v2.0.fa",
        {**right_seqs, "chrY": right_seqs["chrY"] + "A" * 200},
    )
    _write_bgzf_fasta(t2t_plain, genomes / "chm13v2.0.fa.gz")

    work = tmp_path / "work"
    work.mkdir()
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        *[f"@SQ\tSN:{c}\tLN:{len(right_seqs[c])}" for c in CONTIGS],
        "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
    ]
    for contig in ("chrY", "chrM"):
        genome = right_seqs[contig]
        lines += [
            f"{contig}_0\t99\t{contig}\t101\t60\t100M\t=\t301\t300\t"
            f"{genome[100:200]}\t{'I' * 100}\tRG:Z:rg1",
            f"{contig}_0\t147\t{contig}\t301\t60\t100M\t=\t101\t-300\t"
            f"{genome[300:400]}\t{'I' * 100}\tRG:Z:rg1",
        ]
    bam = sam_to_bam(lines, work / "full.bam")
    cram = work / "full.cram"
    run_command(["samtools", "view", "-C", "-T", str(right_gz), "-o", str(cram), bam])
    run_command(["samtools", "index", str(cram)])

    # Execution parity: find_fasta_by_signature picks the first SN/LN match (a_wrong_m5.fa.gz).
    assert base_args(
        str(cram),
        ref=lib,
        outdir=tmp_path / "out_first",
        threads=1,
        memory=None,
    ).ref == str(wrong_gz)

    _bind_default_library(lib, monkeypatch)

    with _serve(tmp_path, [tmp_path], network="off") as client:
        for route in ("/estimate", "/estimate?check_dependencies=1"):
            status, blocked = client.request(
                "POST",
                route,
                {
                    "op": "extract/y-mt-extract",
                    "params": {
                        "input": str(cram),
                        "ref": str(lib),
                        "outdir": str(work),
                        "t2t": True,
                    },
                },
            )
            assert status == 200 and not blocked["ready"], (route, blocked)
            assert any(
                d["code"] == "reference_unconfirmed" and d["severity"] == "error"
                for d in blocked["diagnostics"]
            ), (route, blocked)

        # Padding the first candidate's .fai past 8 MiB must NOT treat it as a non-match
        # and let hs38.fa.gz win: execution still selects a_wrong_m5.fa.gz unbounded.
        wrong_fai = Path(f"{wrong_gz}.fai")
        os.truncate(wrong_fai, _METADATA_LIMIT + 1)
        assert base_args(
            str(cram),
            ref=lib,
            outdir=tmp_path / "out_first_oversized",
            threads=1,
            memory=None,
        ).ref == str(wrong_gz)

        with _forbid_open(monkeypatch, wrong_fai):
            assert yfull_realign.yfull_realign_mappers(cram, ref=lib) == ("bwa",)
            for route, t2t_flag in (
                ("/estimate", True),
                ("/estimate?check_dependencies=1", True),
                ("/estimate", False),
            ):
                status, oversized = client.request(
                    "POST",
                    route,
                    {
                        "op": "extract/y-mt-extract",
                        "params": {
                            "input": str(cram),
                            "ref": str(lib),
                            "outdir": str(work),
                            "t2t": t2t_flag,
                        },
                    },
                )
                assert status == 200 and not oversized["ready"], (
                    route,
                    t2t_flag,
                    oversized,
                )
                assert any(
                    d["code"] == "reference_unconfirmed"
                    and d["severity"] == "error"
                    and wrong_fai.name in d["message"]
                    for d in oversized["diagnostics"]
                ), (route, t2t_flag, oversized)

        # Removing the mismatching first candidate lets both execution and preflight select hs38.fa.gz.
        for sidecar in genomes.glob("a_wrong_m5.*"):
            sidecar.unlink()
        assert base_args(
            str(cram),
            ref=lib,
            outdir=tmp_path / "out_second",
            threads=1,
            memory=None,
        ).ref == str(right_gz)
        status, ready = client.request(
            "POST",
            "/estimate",
            {
                "op": "extract/y-mt-extract",
                "params": {
                    "input": str(cram),
                    "ref": str(lib),
                    "outdir": str(work),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and ready["ready"], ready
