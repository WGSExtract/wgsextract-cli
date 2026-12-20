import os
import random
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fake_tool_launchers import only_tools, python_tool
from tests.fakes.pixi import fake_pixi as fake_pixi
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_tools, write_fasta, write_read_pairs
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_bytes
from tests.vep_pgs_helpers import atomic_fixture_cache
from wgsextract_cli import api
from wgsextract_cli.core import bwa_mem2, process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.alignment import bwa_index
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

SNP = 2_500  # 0-based position of the planted SNP
_THIS_FILE = Path(__file__).resolve()


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    real_pr_terminate = process_registry.terminate_trees
    real_utils_terminate = core_utils.terminate_trees

    def _safe_pr_terminate(processes: Sequence[Any]) -> None:
        real = [p for p in processes if (getattr(p, "pid", 0) or 0) > 0]
        if real:
            real_pr_terminate(real)

    def _safe_utils_terminate(processes: Sequence[Any]) -> None:
        real = [p for p in processes if (getattr(p, "pid", 0) or 0) > 0]
        if real:
            real_utils_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_pr_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_utils_terminate)

    resolved_tools: dict[str, Path] = {}
    for tool_name in ("bcftools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and cacheable_tool(configured):
            try:
                resolved_tools[tool_name] = Path(configured).resolve()
            except OSError:
                pass
    if not resolved_tools:
        return
    prev_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn
    if fast_spawn is prev_spawn:
        return

    def _matches_preresolved(exe: str) -> bool:
        try:
            has_sep = (
                os.sep in exe
                or "/" in exe
                or (os.altsep is not None and os.altsep in exe)
            )
            candidate = exe if has_sep else shutil.which(exe)
            if not candidate:
                return False
            resolved = Path(candidate).resolve()
        except OSError:
            return False
        return resolved in resolved_tools.values()

    def _safe_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        if len(cmd_list) < 2 or cmd_list[1:] == ["--version"]:
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        if kwargs.get("env") is not None and not os.path.isabs(cmd_list[0]):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        if not _matches_preresolved(cmd_list[0]):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        return fast_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _safe_spawn)


def _align(r1, ref, **overrides):
    values = {"r1": r1, "ref": ref, "species": "dog", "threads": 2, "memory": "100M"}
    return api.reads.align(api.ReadsAlignParams(**(values | overrides)))


def _planted_snp_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, str, int]:
    rng = random.Random(3)
    genome = "".join(rng.choice("ACGT") for _ in range(5_000))
    alt = "A" if genome[SNP] != "A" else "C"
    sample = genome[:SNP] + alt + genome[SNP + 1 :]
    starts = rng.sample(range(len(sample) - 300), 600)
    starts.append(starts[0])  # one duplicate fragment

    names = (
        "ref.fa",
        "ref.fa.fai",
        *(f"ref.fa{s}" for s in bwa_index.INDEX_SUFFIXES),
        "reads_R1.fq",
        "reads_R2.fq",
    )

    def build(root: Path) -> None:
        ref = write_fasta(root / "ref.fa", {"chr1": genome})
        run_command(["bwa", "index", str(ref)])
        write_read_pairs(sample, root / "reads_R1.fq", root / "reads_R2.fq", starts)

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "reads-align-species"),
        b"planted-snp-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools", "bwa"),
        names=names,
        build=build,
    )
    return cached, genome[SNP], alt, len(starts)


def _alignment_summary(
    path: Path, ref: Path, fmt: str
) -> tuple[str, list[tuple[str, int]]]:
    if _pysam is not None:
        mode = "rc" if fmt == "CRAM" else "rb"
        with _pysam.AlignmentFile(str(path), mode, reference_filename=str(ref)) as af:
            header = str(af.header)
            reads = [(r.query_name or "", r.flag) for r in af.fetch(until_eof=True)]
        return header, reads
    view = ["samtools", "view", "-T", str(ref)]
    header = run_command([*view, "-H", str(path)], capture_output=True).stdout
    reads = [
        (cols[0], int(cols[1]))
        for line in run_command([*view, str(path)], capture_output=True).stdout.split(
            "\n"
        )
        if line
        for cols in (line.split("\t"),)
    ]
    return header, reads


def _vcf_query_lines(vcf: Path) -> str:
    if _pysam is not None:
        lines: list[str] = []
        with _pysam.VariantFile(str(vcf)) as vf:
            assert len(vf.header.samples) == 1
            for rec in vf:
                alt_str = ",".join(rec.alts) if rec.alts else "."
                sample = rec.samples[0]
                alleles = sample.get("GT")
                sep = "|" if sample.phased else "/"
                gt = (
                    sep.join("." if a is None else str(a) for a in alleles)
                    if alleles
                    else "."
                )
                lines.append(f"{rec.chrom}\t{rec.pos}\t{rec.ref}\t{alt_str}\t{gt}\n")
        return "".join(lines)
    return run_command(
        ["bcftools", "query", "-f", "%CHROM\t%POS\t%REF\t%ALT\t[%GT]\n", str(vcf)],
        capture_output=True,
    ).stdout


@needs_tools("bwa", "samtools", "bcftools")
@pytest.mark.parametrize(("paired", "fmt"), [(True, "BAM"), (False, "CRAM")])
def test_pet_align_calls_a_planted_snp(tmp_path, tmp_path_factory, paired, fmt):
    cached, ref_base, alt, n_starts = _planted_snp_fixture(tmp_path_factory)
    for name in (
        "ref.fa",
        "ref.fa.fai",
        *(f"ref.fa{s}" for s in bwa_index.INDEX_SUFFIXES),
        "reads_R1.fq",
        "reads_R2.fq",
    ):
        shutil.copy2(cached / name, tmp_path / name)
    ref = tmp_path / "ref.fa"
    r1, r2 = tmp_path / "reads_R1.fq", tmp_path / "reads_R2.fq"
    outdir = tmp_path / "out"

    result = _align(r1, ref, r2=r2 if paired else None, format=fmt, outdir=outdir)

    # Both mates go into one output, named without the mate marker.
    stem = "reads" if paired else "reads_R1"
    out = outdir / f"{stem}_dog.{fmt.lower()}"
    vcf = outdir / f"{stem}_dog.vcf.gz"
    assert {(Path(o.path), o.role) for o in result.outputs} >= {
        (out, "alignment"),
        (vcf, "variants"),
    }
    assert result.metrics["species"] == "dog"
    assert Path(f"{out}.{'bai' if fmt == 'BAM' else 'crai'}").is_file()
    header, reads = _alignment_summary(out, ref, fmt)
    assert "SO:coordinate" in header
    assert "\tSM:reads\t" in header  # the sample is named, not the BAM path
    assert len(reads) == n_starts * (2 if paired else 1)
    dups = [name for name, flag in reads if flag & 0x400]
    assert len(dups) == (2 if paired else 1)
    assert set(dups) <= {"p0", f"p{n_starts - 1}"}

    assert Path(f"{vcf}.csi").is_file()
    calls = _vcf_query_lines(vcf)
    assert calls == f"chr1\t{SNP + 1}\t{ref_base}\t{alt}\t1/1\n"


needs_pet_tools = needs_tools("bwa", "samtools", "bcftools", "bgzip")


def _write_single_end_reads(genome: str, r1: Path, starts: list[int]) -> None:
    """Write 100 bp single-end reads matching ``write_read_pairs``'s R1."""
    qual = "I" * 100
    r1.parent.mkdir(parents=True, exist_ok=True)
    with open(r1, "w", encoding="utf-8") as f1:
        f1.writelines(
            f"@p{i}\n{genome[start : start + 100]}\n+\n{qual}\n"
            for i, start in enumerate(starts)
        )


def _dog(tmp_path: Path, fasta: str = "dog.fa", reads: int = 200) -> tuple[Path, Path]:
    """A 5 kb reference and ``reads`` single-end reads from it, rex_R1.fq."""
    rng = random.Random(5)
    genome = "".join(rng.choice("ACGT") for _ in range(5_000))
    ref = write_fasta(tmp_path / fasta, {"chr1": genome})
    starts = [i * 23 % 4_600 for i in range(reads)]
    _write_single_end_reads(genome, tmp_path / "rex_R1.fq", starts)
    return ref, tmp_path / "rex_R1.fq"


def _dog_cached(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    reads: int,
    aligner: str,
) -> tuple[Path, Path]:
    suffixes = (
        bwa_mem2.INDEX_SUFFIXES if aligner == "bwa-mem2" else bwa_index.INDEX_SUFFIXES
    )
    names = (
        "dog.fa",
        "dog.fa.fai",
        *(f"dog.fa{s}" for s in suffixes),
        "rex_R1.fq",
    )

    def build(root: Path) -> None:
        ref, _ = _dog(root, reads=reads)
        run_command([aligner, "index", str(ref)])

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "reads-align-species"),
        f"dog-{aligner}-{reads}-v1".encode(),
        source_files=(_THIS_FILE,),
        tools=("samtools", aligner),
        names=names,
        build=build,
    )
    for name in names:
        shutil.copy2(cached / name, tmp_path / name)
    return tmp_path / "dog.fa", tmp_path / "rex_R1.fq"


def _programs(bam: Path) -> list[str]:
    if _pysam is not None:
        with _pysam.AlignmentFile(str(bam), "rb") as af:
            header_text = str(af.header)
        return [line for line in header_text.splitlines() if line.startswith("@PG")]
    header = run_command(["samtools", "view", "-H", str(bam)], capture_output=True)
    return [line for line in header.stdout.splitlines() if line.startswith("@PG")]


@needs_pet_tools
def test_species_reference_comes_from_the_library(tmp_path):
    library = tmp_path / "lib"
    _, reads = _dog(tmp_path)
    with pytest.raises(api.CommandFailed, match="cat not found.*ref get"):
        _align(reads, library, species="cat")

    plain, _ = _dog(
        library / "genomes", "GCF_018350175.1_F.catus_Fca126_mat1.0_genomic.fna"
    )
    fasta = f"{plain}.gz"
    fast_bgzip_bytes(fasta, plain.read_bytes())
    plain.unlink()
    _align(reads, library, species="cat")

    bam = tmp_path / "WGSEv6" / "rex_R1_cat.bam"
    rg = "@RG\\tID:rex_R1\\tSM:rex\\tLB:rex\\tPL:ILLUMINA"
    # contract: bwa's -K batch size keeps alignments the same whatever -t
    bwa = f"CL:bwa mem -K 100000000 -t 2 -R {rg} {fasta} {reads}"
    assert any(bwa in line for line in _programs(bam))
    assert Path(f"{fasta}.bwt").is_file()  # indexed in the library
    assert (tmp_path / "WGSEv6" / "rex_R1_cat.vcf.gz.csi").is_file()


@needs_pet_tools
@pytest.mark.parametrize(
    ("memory", "sort_memory"), [("512M", "256M"), ("128M", "128M")]
)
def test_bwa_mem2_aligns_when_the_reference_has_its_index(
    tmp_path, tmp_path_factory, ram, memory, sort_memory
):
    ram(64 * 1024**3)  # bwa-mem2 is only chosen when its pipeline fits
    if not shutil.which("bwa-mem2"):
        pytest.skip("bwa-mem2 missing")
    # Enough reads to fill 256M a thread: a sort gets no more than its reads
    # can fill (#781, sort buffers samtools couldn't reserve).
    ref, reads = _dog_cached(
        tmp_path, tmp_path_factory, reads=28_000, aligner="bwa-mem2"
    )

    _align(reads, ref, memory=memory)

    programs = _programs(tmp_path / "WGSEv6" / "rex_R1_dog.bam")
    # The Windows launcher re-executes a CPU-specific build, which names CL.
    (aligner,) = [line for line in programs if "\tPN:bwa-mem2\t" in line]
    assert " mem -K 100000000 " in aligner
    # bwa-mem2 holds more memory, so its sort gets less, down to a floor.
    sort = next(line for line in programs if "CL:samtools sort" in line)
    assert f" -m {sort_memory} " in sort
    assert not Path(f"{ref}.bwt").exists()  # no bwa index built


@needs_pet_tools
def test_missing_reads_or_reference_are_reported(tmp_path):
    _, reads = _dog(tmp_path)
    before = sorted(tmp_path.iterdir())
    with pytest.raises(api.UsageError, match="--r1 is required"):
        api.ReadsAlignParams(ref=tmp_path, species="dog")
    with pytest.raises(api.UsageError, match="--gpu does not apply to --species dog"):
        api.ReadsAlignParams(r1=reads, ref=tmp_path, species="dog", gpu=True)
    with pytest.raises(
        api.UsageError, match="--aligner does not apply to --species cat"
    ):
        api.ReadsAlignParams(r1=reads, ref=tmp_path, species="cat", aligner="bwa-mem2")
    with pytest.raises(
        api.UsageError, match="--output-profile does not apply to --species dog"
    ):
        api.ReadsAlignParams(
            r1=reads, ref=tmp_path, species="dog", output_profile="archive"
        ).preflight()
    with pytest.raises(api.CommandFailed, match="--r2"):
        _align(reads, tmp_path, r2=tmp_path / "gone.fq")
    with pytest.raises(api.CommandFailed, match="--ref"):
        _align(reads, None)
    with pytest.raises(api.CommandFailed, match="not found at .*gone\\.fa\\.$"):
        _align(reads, tmp_path / "gone.fa")
    assert sorted(tmp_path.iterdir()) == before


@needs_pet_tools
def test_alignment_failure_is_reported(tmp_path):
    ref, reads = _dog(tmp_path)
    for suffix in (".amb", ".ann", ".bwt", ".pac", ".sa"):  # a corrupt index
        Path(f"{ref}{suffix}").write_text("not an index\n", encoding="utf-8")
    with pytest.raises(api.CommandFailed, match="Alignment failed in bwa mem"):
        _align(reads, ref, outdir=tmp_path / "out")
    assert list((tmp_path / "out").iterdir()) == []


_FAILING_INDEX = """\
import subprocess, sys
if sys.argv[1] == "index":  # the disk fills while the index is written
    open(sys.argv[-1] + ".csi", "wb").write(b"partial")
    sys.exit(1)
sys.exit(subprocess.call([{real!r}, *sys.argv[1:]]))
"""


@needs_pet_tools
def test_failed_vcf_indexing_removes_the_vcf_and_its_partial_index(
    tmp_path, tmp_path_factory, request
):
    real = shutil.which("bcftools")
    ref, reads = _dog_cached(tmp_path, tmp_path_factory, reads=200, aligner="bwa")
    bindir = only_tools(request, "bwa", "samtools", "bgzip")
    python_tool(bindir, "bcftools", _FAILING_INDEX.format(real=real))
    out = tmp_path / "out"
    with pytest.raises(api.CommandFailed, match="Variant calling error"):
        _align(reads, ref, outdir=out)
    assert sorted(p.name for p in out.iterdir()) == [
        "manifests",
        "rex_R1_dog.bam",
        "rex_R1_dog.bam.bai",
    ]


@needs_pet_tools
def test_failed_variant_calling_leaves_no_partial_vcf(tmp_path, tmp_path_factory):
    ref, reads = _dog_cached(tmp_path, tmp_path_factory, reads=200, aligner="bwa")
    Path(f"{ref}.fai").write_text("chr1\tnot a length\n", encoding="utf-8")
    out = tmp_path / "out"
    with pytest.raises(
        api.CommandFailed, match="Variant calling failed in bcftools mpileup"
    ):
        _align(reads, ref, outdir=out)
    assert sorted(p.name for p in out.iterdir()) == [
        "manifests",
        "rex_R1_dog.bam",
        "rex_R1_dog.bam.bai",
    ]


def test_reads_align_species_ignores_configured_input_path_and_keeps_tested_cert(
    tmp_path,
):
    """P1 + P2: config.toml input_path does not conflict with --species dog|cat,
    and certification distinguishes human Validated vs pet Tested."""
    from wgsextract_cli.api._params import (
        from_namespace,
        output_directory_default,
        with_config_defaults,
    )
    from wgsextract_cli.cli.parser import build_parser, parse_args
    from wgsextract_cli.commands._certification import command_certification
    from wgsextract_cli.core import config

    cat_dir = tmp_path / "cat_reads"
    cat_dir.mkdir()
    cat_fq = cat_dir / "cat_R1.fastq.gz"
    cat_ref = tmp_path / "cat.fa"
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    cfg_input = other_dir / "human.bam"
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(f'input_path = "{cfg_input.as_posix()}"\n', encoding="utf-8")

    with config.scoped_config(cfg_file):
        root, base = build_parser()
        args, _explicit = parse_args(
            root,
            base,
            [
                "reads",
                "align",
                "--species",
                "cat",
                "--r1",
                str(cat_fq),
                "--ref",
                str(cat_ref),
            ],
        )
        assert args.input is None
        parsed = from_namespace(api.ReadsAlignParams, args)
        assert parsed.input is None and parsed.species == "cat"

        filled = with_config_defaults(
            api.ReadsAlignParams(r1=cat_fq, species="cat", ref=cat_ref)
        )
        assert filled.input is None
        assert (
            Path(
                output_directory_default(
                    api.ReadsAlignParams, {"r1": cat_fq, "input": None}
                )
                or ""
            )
            == cat_dir / "WGSEv6"
        )

        # Explicit --input on --species cat is STILL rejected.
        args_bad, _ = parse_args(
            root,
            base,
            [
                "reads",
                "align",
                "--species",
                "cat",
                "--r1",
                str(cat_fq),
                "--ref",
                str(cat_ref),
                "--input",
                str(cfg_input),
            ],
        )
        with pytest.raises(
            api.UsageError, match="--input does not apply to --species cat"
        ):
            from_namespace(api.ReadsAlignParams, args_bad)

    cert = command_certification("reads align")
    assert cert.level.value == "Validated"
    assert "Tested" in cert.summary and "--species dog|cat" in cert.summary


@needs_pet_tools
def test_pet_align_records_tested_certification_on_result(tmp_path, tmp_path_factory):
    ref, reads = _dog_cached(tmp_path, tmp_path_factory, reads=50, aligner="bwa")
    result = _align(reads, ref, outdir=tmp_path / "out")
    assert result.certification == "Tested"


def test_pet_align_failed_preflight_still_records_tested_certification(
    tmp_path, capsys
):
    """P2: species-specific Tested certification is recorded before preflight in API and CLI."""
    import json

    from wgsextract_cli.main import main

    reads = tmp_path / "cat_R1.fastq.gz"
    reads.write_bytes(b"")
    ref = tmp_path / "cat.fa"
    ref.write_text(">chr1\nACGT\n", encoding="utf-8")

    # Python API: failing preflight with explicit native_aligners still reports Tested.
    api_result = api.reads.align(
        api.ReadsAlignParams(
            r1=reads, ref=ref, species="cat", native_aligners="off", outdir=tmp_path
        ),
        check=False,
    )
    assert api_result.error is not None
    assert (
        "--native-aligners does not apply to --species cat" in api_result.error.message
    )
    assert api_result.certification == "Tested"

    # CLI dispatch: failing preflight in --json mode still reports Tested, never Validated.
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "--json",
                "reads",
                "align",
                "--species",
                "cat",
                "--r1",
                str(reads),
                "--ref",
                str(ref),
                "--native-aligners",
                "off",
                "--outdir",
                str(tmp_path),
            ]
        )
    assert exc.value.code == 2
    cli_doc = json.loads(capsys.readouterr().out)
    assert cli_doc["certification"] == "Tested"
