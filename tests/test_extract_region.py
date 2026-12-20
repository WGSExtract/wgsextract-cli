"""`reads region`: one region (chrM, chrY, both, or autosomes and X) as any
of a BAM, a VCF and a consensus FASTA, on a tiny BAM with planted SNPs."""

import json
import logging
import os
import random
import shutil
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib, sam_to_bam, vcf_calls, write_fasta
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()
_PYSAM_LOCK = threading.Lock()

CONTIGS = ("chr1", "chr7", "chrX", "chrY", "chrM")
SNP = 300  # 1-based; chr1 is heterozygous here, chrX/chrY/chrM all-ALT
STARTS = [201 + 8 * i for i in range(12)]  # every read covers SNP
IUPAC = {frozenset("AC"): "M", frozenset("AG"): "R", frozenset("AT"): "W"}
IUPAC |= {frozenset("CG"): "S", frozenset("CT"): "Y", frozenset("GT"): "K"}


def _alt(base: str) -> str:
    return {"A": "C", "C": "G", "G": "T", "T": "A"}[base]


def _with_alt(seq: str) -> str:
    return seq[: SNP - 1] + _alt(seq[SNP - 1]) + seq[SNP:]


def _write_bam(lines: list[str], bam_path: Path, *, index: bool = True) -> str:
    if _pysam is not None:
        header_lines = [line for line in lines if line.startswith("@")]
        body_lines = [line for line in lines if not line.startswith("@")]
        header = _pysam.AlignmentHeader.from_text("\n".join(header_lines) + "\n")
        raw = bam_path.with_suffix(".unsorted.bam") if index else bam_path
        with _pysam.AlignmentFile(str(raw), "wb", header=header) as out:
            for line in body_lines:
                out.write(_pysam.AlignedSegment.fromstring(line, out.header))
        if index:
            _pysam.sort("-o", str(bam_path), str(raw))
            raw.unlink(missing_ok=True)
            _pysam.index(str(bam_path))
        return str(bam_path)
    return sam_to_bam(lines, bam_path)


def _format_gt(sample: Any) -> str:
    alleles = sample.get("GT")
    if not alleles:
        return "."
    sep = "|" if sample.phased else "/"
    return sep.join("." if allele is None else str(allele) for allele in alleles)


def _fast_vcf_calls(vcf: str | Path) -> list[tuple[str, ...]]:
    if _pysam is not None:
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(str(vcf)) as vf:
                    if len(vf.header.samples) == 1:
                        sample_name = vf.header.samples[0]
                        return [
                            (
                                rec.chrom,
                                str(rec.pos),
                                rec.ref,
                                ",".join(rec.alts) if rec.alts else ".",
                                _format_gt(rec.samples[sample_name]),
                            )
                            for rec in vf
                        ]
            except (OSError, ValueError):
                pass
            finally:
                _pysam.set_verbosity(prev)
    return vcf_calls(vcf)


def _install_fast_bam_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route strictly matched read-only ``samtools view -H`` / ``idxstats`` on
    ``.bam`` files through libhts (pysam); CRAMs and other flags pass through."""
    if _pysam is None:
        return
    configured = get_tool_path("samtools")
    if not configured or not cacheable_tool(configured):
        return
    try:
        samtools_expected = Path(configured).resolve()
    except OSError:
        return

    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        exe = cmd[0] if cmd else None
        env = kwargs.get("env")
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if (
            isinstance(exe, str)
            and isinstance(env, Mapping)
            and isinstance(env.get("PATH"), str)
            and Path(exe).stem.lower() == "samtools"
            and len(cmd) >= 3
            and same_cwd
            and compatible_stdin
        ):
            cmd_list = [str(part) for part in cmd]
            path_env = env["PATH"]
            try:
                located = (
                    shutil.which(exe, path=path_env)
                    if os.sep not in exe and "/" not in exe
                    else exe
                )
                matched = bool(located and Path(located).resolve() == samtools_expected)
            except OSError:
                matched = False

            if matched:
                args = cmd_list[1:]
                stdout_text: str | None = None
                if (
                    len(args) == 3
                    and args[0] == "view"
                    and args[1] == "-H"
                    and args[2] != "-"
                    and args[2].lower().endswith(".bam")
                    and Path(args[2]).is_file()
                ):
                    with _PYSAM_LOCK:
                        prev = _pysam.set_verbosity(0)
                        try:
                            with _pysam.AlignmentFile(args[2], "rb") as aln:
                                stdout_text = str(aln.header)
                        except (OSError, ValueError):
                            stdout_text = None
                        finally:
                            _pysam.set_verbosity(prev)
                elif (
                    len(args) == 2
                    and args[0] == "idxstats"
                    and args[1] != "-"
                    and args[1].lower().endswith(".bam")
                    and Path(args[1]).is_file()
                    and Path(f"{args[1]}.bai").is_file()
                ):
                    with _PYSAM_LOCK:
                        prev = _pysam.set_verbosity(0)
                        try:
                            with _pysam.AlignmentFile(args[1], "rb") as aln:
                                lines = [
                                    f"{stat.contig}\t{aln.get_reference_length(stat.contig)}\t{stat.mapped}\t{stat.unmapped}\n"
                                    for stat in aln.get_index_statistics()
                                ]
                                lines.append(f"*\t0\t0\t{aln.nocoordinate}\n")
                                stdout_text = "".join(lines)
                        except (OSError, ValueError):
                            stdout_text = None
                        finally:
                            _pysam.set_verbosity(prev)

                if stdout_text is not None:
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    stdout_target = kwargs.get("stdout")
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stderr_target = None
                    out_stream, out_data = _deliver_stream(
                        stdout_target,
                        stdout_text,
                        text=text,
                        fallback_stream=None,
                    )
                    err_stream, err_data = _deliver_stream(
                        stderr_target,
                        "",
                        text=text,
                        fallback_stream=None,
                    )
                    return _CompletedProcess(
                        cmd_list,
                        0,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )

        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(autouse=True)
def _fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)
    _install_fast_bam_queries(monkeypatch)


def _genome_seqs() -> dict[str, str]:
    rng = random.Random(11)
    return {c: "".join(rng.choice("ACGT") for _ in range(1000)) for c in CONTIGS}


@pytest.fixture(scope="module")
def genome(tmp_path_factory):
    """A reference with a declared assembly and male and female BAMs; the
    male has no chr7 reads. Reads are named <contig>_<start>."""
    seqs = _genome_seqs()
    cache_dir = shared_basetemp_cache(tmp_path_factory, "extract-region-genome")
    cached_names = (
        "hg38/ref.fa",
        "hg38/ref.fa.fai",
        "hg38/ref.dict",
        "male.bam",
        "male.bam.bai",
        "female.bam",
        "female.bam.bai",
        "wgsextract.sample.toml",
    )

    def _build(root: Path) -> None:
        write_fasta(root / "hg38" / "ref.fa", seqs, assembly="GRCh38")

        def reads(contig):
            alt = _with_alt(seqs[contig])
            return [
                f"{contig}_{s}\t0\t{contig}\t{s}\t60\t100M\t*\t0\t0\t"
                # chr1: every other read carries the ALT, a heterozygous SNP.
                f"{(alt if contig != 'chr1' or i % 2 else seqs[contig])[s - 1 : s + 99]}"
                f"\t{'I' * 100}"
                for i, s in enumerate(STARTS)
            ]

        header = [f"@SQ\tSN:{c}\tLN:1000" for c in CONTIGS]
        male = _write_bam(
            header + [r for c in CONTIGS if c != "chr7" for r in reads(c)],
            root / "male.bam",
        )
        female = _write_bam(
            header + [r for c in ("chr1", "chr7", "chrX", "chrM") for r in reads(c)],
            root / "female.bam",
        )
        fast_run_wgsextract("library", "facts", "set", "--input", male, "--sex", "Male")
        fast_run_wgsextract(
            "library", "facts", "set", "--input", female, "--sex", "Female"
        )

    cached = atomic_fixture_cache(
        cache_dir,
        b"extract-region-genome-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=cached_names,
        build=_build,
    )
    root = tmp_path_factory.mktemp("region")
    for name in cached_names:
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cached / name, dest)
    return {
        "ref": str(root / "hg38" / "ref.fa"),
        "seqs": dict(seqs),
        "male": str(root / "male.bam"),
        "female": str(root / "female.bam"),
    }


def _region(bam: str, outdir: Path, target: str, *extra: str) -> None:
    fast_run_wgsextract(
        "reads", "region", "--input", bam, "--outdir", str(outdir),
        "--target", target, *extra,
    )  # fmt: skip


def _names(bam) -> set[str]:
    if _pysam is not None:
        with _pysam.AlignmentFile(str(bam), "rb") as aln:
            return {read.query_name or "" for read in aln.fetch(until_eof=True)}
    out = run_command(["samtools", "view", str(bam)], capture_output=True).stdout
    return {line.split("\t")[0] for line in out.splitlines()}


def _on(*contigs: str) -> set[str]:
    return {f"{c}_{s}" for c in contigs for s in STARTS}


def _fasta(path: Path) -> dict[str, str]:
    records: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(">"):
            name = line[1:].split()[0]
            records[name] = ""
        else:
            records[name] += line
    return records


@pytest.mark.parametrize(
    ("target", "name", "contigs"),
    [
        ("mt", "male_mtDNA.bam", ["chrM"]),
        ("y", "male_Y.bam", ["chrY"]),
        ("ymt", "male_Y_MT.bam", ["chrY", "chrM"]),
        ("autox", "male_autosomes_X.bam", ["chr1", "chrX"]),
    ],
)
def test_bam_keeps_only_the_targets_reads(genome, tmp_path, target, name, contigs):
    _region(genome["male"], tmp_path, target, "--formats", "bam")
    assert _names(tmp_path / name) == _on(*contigs)
    assert sorted(
        p.name for p in tmp_path.iterdir() if not p.match(".wgse_publish-*.guard")
    ) == [name, f"{name}.bai"]


def test_ymt_vcf_and_fasta_carry_the_planted_snp_on_both_contigs(genome, tmp_path):
    _region(
        genome["male"],
        tmp_path,
        "ymt",
        "--formats",
        "vcf,fasta",
        "--ref",
        genome["ref"],
    )
    seqs = genome["seqs"]
    assert _fast_vcf_calls(tmp_path / "male_Y_MT.vcf.gz") == [
        (c, str(SNP), seqs[c][SNP - 1], _alt(seqs[c][SNP - 1]), "1")
        for c in ("chrY", "chrM")
    ]
    assert _fasta(tmp_path / "male_Y_MT.fasta") == {
        c: _with_alt(seqs[c]) for c in ("chrY", "chrM")
    }
    # The calls are made from the input; no temporary BAM is left.
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "male_Y_MT.fasta", "male_Y_MT.vcf.gz", "male_Y_MT.vcf.gz.tbi",
    ]  # fmt: skip


def test_fasta_alone_keeps_no_vcf(genome, tmp_path):
    _region(
        genome["male"], tmp_path, "mt", "--formats", "fasta", "--ref", genome["ref"]
    )
    assert _fasta(tmp_path / "male_MT.fasta") == {
        "chrM": _with_alt(genome["seqs"]["chrM"])
    }
    assert [p.name for p in tmp_path.iterdir()] == ["male_MT.fasta"]


def test_autox_calls_diploid_snps_and_writes_heterozygous_ones_as_iupac(
    genome, tmp_path
):
    _region(
        genome["male"],
        tmp_path,
        "autox",
        "--formats",
        "vcf,fasta",
        "--ref",
        genome["ref"],
    )
    seqs = genome["seqs"]
    calls = {c[0]: c for c in _fast_vcf_calls(tmp_path / "male_autosomes_X.vcf.gz")}
    assert sorted(calls) == ["chr1", "chrX"]  # never chrY or chrM
    assert calls["chr1"][4] in ("0/1", "1/0")
    assert calls["chrX"][4] == "1"  # a man's chrX is called haploid
    ref1 = seqs["chr1"][SNP - 1]
    het = IUPAC[frozenset((ref1, _alt(ref1)))]
    assert _fasta(tmp_path / "male_autosomes_X.fasta") == {
        "chr1": seqs["chr1"][: SNP - 1] + het + seqs["chr1"][SNP:],
        "chr7": seqs["chr7"],
        "chrX": _with_alt(seqs["chrX"]),
    }


def test_y_of_a_female_sample_warns_it_holds_no_y_dna(genome, tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        _region(genome["female"], tmp_path, "y", "--formats", "bam")
    assert _names(tmp_path / "female_Y.bam") == set()
    assert "appears female" in caplog.text
    assert "a female sample has none" in caplog.text


@pytest.fixture
def moved_reference_cram(tmp_path):
    """A CRAM whose header has GRCh38's chrX/chrY lengths, so the sex check
    measures depth, and whose reference was moved after writing: htslib can't
    find it from the header, only --ref can."""
    seq = "".join(random.Random(5).choice("ACGT") for _ in range(1000))
    written = write_fasta(tmp_path / "written" / "ref.fa", {"chr7": seq})
    header = [
        "@SQ\tSN:chr7\tLN:1000",
        # M5s stand in for the absent sequences, so htslib needn't embed them.
        "@SQ\tSN:chrX\tLN:156040895\tM5:" + "1" * 32,
        "@SQ\tSN:chrY\tLN:57227415\tM5:" + "2" * 32,
    ]
    reads = [
        f"r{s}\t0\tchr7\t{s}\t60\t100M\t*\t0\t0\t{seq[s - 1 : s + 99]}\t{'I' * 100}"
        for s in range(1, 900, 10)
    ]
    bam = _write_bam(header + reads, tmp_path / "sample.bam")
    cram = tmp_path / "sample.cram"
    run_command(
        ["samtools", "view", "-C", "--output-fmt-option", "embed_ref=0"]
        + ["-T", str(written), "-o", str(cram), bam]
    )
    run_command(["samtools", "index", str(cram)])
    written.parent.rename(tmp_path / "moved")
    return cram, tmp_path / "moved" / "ref.fa"


def test_issue_1249_y_sex_check_uses_the_reference_or_says_it_was_skipped(
    moved_reference_cram, tmp_path
):
    cram, ref = moved_reference_cram
    with_ref = api.reads.region(
        api.ExtractRegionParams(
            input=cram, ref=ref, outdir=tmp_path / "ref", target="y", formats="bam"
        )
    )
    assert "sex_check_skipped" not in {w.code for w in with_ref.warnings}
    # No reference anywhere: the empty chrY still extracts, but the female
    # check can't read chr7 and must say so rather than pass silently.
    without = api.reads.extract(
        api.ReadsExtractParams(region="y", input=cram, outdir=tmp_path / "no_ref")
    )
    assert "sex_check_skipped" in {w.code for w in without.warnings}


@pytest.mark.parametrize(
    ("x_length", "y_length"),
    [(None, 57227415), (154259566, 62460029)],
    ids=["no-x", "t2t"],
)
def test_issue_1249_y_extraction_warns_when_nonpar_sampling_cannot_start(
    tmp_path, x_length, y_length
):
    header = [f"@SQ\tSN:chrY\tLN:{y_length}"]
    if x_length is not None:
        header.insert(0, f"@SQ\tSN:chrX\tLN:{x_length}")
    read = f"y_read\t0\tchrY\t100\t60\t10M\t*\t0\t0\t{'A' * 10}\t{'I' * 10}"
    bam = _write_bam([*header, read], tmp_path / "sample.bam")
    outdir = tmp_path / "out"

    result = api.reads.region(
        api.ExtractRegionParams(
            input=Path(bam), outdir=outdir, target="y", formats="bam"
        )
    )

    assert "sex_check_skipped" in {w.code for w in result.warnings}
    assert _names(outdir / "sample_Y.bam") == {"y_read"}


@pytest.mark.parametrize("formats", ["vcf", "fasta", "bam,vcf"])
def test_calling_requires_a_reference_and_writes_nothing_without_one(
    genome, tmp_path, formats
):
    with pytest.raises(WGSExtractError, match="--ref is required"):
        _region(genome["male"], tmp_path, "mt", "--formats", formats)
    assert list(tmp_path.iterdir()) == []


def test_failed_extraction_leaves_no_partial_output(genome, tmp_path):
    # Region queries need the index, so samtools fails after opening its output.
    unindexed = tmp_path / "in" / "male.bam"
    unindexed.parent.mkdir()
    unindexed.write_bytes(Path(genome["male"]).read_bytes())
    outdir = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="Region extraction failed"):
        _region(
            str(unindexed),
            outdir,
            "ymt",
            "--formats",
            "bam,vcf",
            "--ref",
            genome["ref"],
        )
    assert list(outdir.iterdir()) == []


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"target": "mt"}, "one or more of fasta, bam, vcf"),
        ({"target": "mt", "formats": ""}, "one or more of fasta, bam, vcf"),
        ({"target": "mt", "formats": "bam,cram"}, "not cram"),
        ({"target": "ymt", "formats": "bam", "poz": True}, "--poz applies only"),
        ({"target": "y", "formats": "vcf", "poz": True}, "--poz applies only"),
        ({"target": "ymt", "formats": "vcf", "ybrowse": True}, "--ybrowse applies"),
        ({"target": "chr1", "formats": "bam"}, "mt, y, ymt, autox"),
    ],
)
def test_invalid_combinations_are_usage_errors(genome, tmp_path, fields, error):
    with pytest.raises(api.UsageError, match=error):
        api.ExtractRegionParams(input=genome["male"], outdir=tmp_path, **fields)
    assert list(tmp_path.iterdir()) == []


def test_api_reports_each_formats_role_and_the_variant_count(genome, tmp_path):
    result = api.reads.region(
        api.ExtractRegionParams(
            input=genome["male"],
            outdir=tmp_path,
            ref=genome["ref"],
            target="y",
            formats="bam,vcf,fasta",
        )
    )
    assert (result.status, result.exit_code) == ("ok", 0)
    assert {o.role: Path(o.path).name for o in result.outputs} == {
        "y_bam": "male_Y.bam",
        "y_vcf": "male_Y.vcf.gz",
        "y_fasta": "male_Y.fasta",
    }
    assert result.metrics["variants"] == 1


def test_997_autox_calling_preserves_the_original_auto_thread_plan(
    genome, tmp_path, monkeypatch
):
    from tests.test_alignment_commands import _m1_core_levels
    from wgsextract_cli.core.config import settings

    _m1_core_levels(monkeypatch)
    monkeypatch.setitem(settings, "cpu_threads", "auto")
    calls = []
    for threads, expected in (
        (
            None,
            {"alignment": 8, "sort": 4, "markdup": 4, "compression": 8, "calling": 8},
        ),
        (
            3,
            dict.fromkeys(
                ("alignment", "sort", "markdup", "compression", "calling"), 3
            ),
        ),
    ):
        out = tmp_path / str(threads)
        result = api.reads.region(
            api.ExtractRegionParams(
                input=genome["male"],
                ref=genome["ref"],
                outdir=out,
                target="autox",
                formats="vcf",
                threads=threads,
            )
        )
        assert result.manifest is not None
        manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
        assert manifest["provenance"]["params"]["thread_plan"] == expected
        calls.append(_fast_vcf_calls(out / "male_autosomes_X.vcf.gz"))
    assert calls[0] and calls[0] == calls[1]
