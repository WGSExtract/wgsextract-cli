"""`ancestry relate` (#614): sex, relatedness and ancestry with somalier.

A tiny genome (chr1, chrX, chrY) with somalier-style sites on it, and BAMs of
a father, a mother, their son and an unrelated woman, each read carrying the
person's alleles at the sites. somalier, samtools and bcftools run for real.
"""

import gzip
import hashlib
import io
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Iterator, Sequence
from contextlib import suppress
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import (
    needs_htslib,
    needs_tools,
    sam_to_bam,
    write_fasta,
)
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import (
    atomic_fixture_cache,
    bgzip_index_fast,
    shared_basetemp_cache,
)
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry.relate import UNCERTAIN, infer_sex
from wgsextract_cli.core import (
    dependencies,
    process_registry,
    runtime,
    somalier_resources,
)
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.pixi_tools import pixi_env_prefix
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline

needs_somalier = needs_tools("somalier")
pytestmark = [
    needs_htslib,
    pytest.mark.skipif(sys.platform == "win32", reason="somalier is Unix-only"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]

_THIS_FILE = Path(__file__).resolve()
_FAMILY_FILES: tuple[str, ...] = (
    "ref.fa",
    "ref.fa.fai",
    "sites.vcf.gz",
    "sites.vcf.gz.tbi",
    "dad.bam",
    "dad.bam.bai",
    "mom.bam",
    "mom.bam.bai",
    "kid.bam",
    "kid.bam.bai",
    "stranger.bam",
    "stranger.bam.bai",
)
_SKETCH_FILES: tuple[str, ...] = (
    "dad.somalier",
    "mom.somalier",
    "kid.somalier",
    "stranger.somalier",
)

CONTIGS = {"chr1": 400_000, "chrX": 150_000, "chrY": 60_000}
STEPS = {"chr1": 200, "chrX": 300, "chrY": 1000}
SWAP = {"A": "C", "C": "G", "G": "T", "T": "A"}


def _get_pysam() -> Any:
    try:
        import pysam
    except ImportError:  # pragma: no cover - Windows/minimal fallback
        return None
    return pysam


@cache
def _direct_somalier_bin() -> Path | None:
    """POSIX ``somalier`` Pixi bin dir when the somalier binary runs directly."""
    if sys.platform == "win32":
        return None
    prefix: Path | None = None
    checkout = runtime.source_checkout_root()
    if checkout is not None:
        candidate = checkout / ".pixi" / "envs" / "somalier"
        if (candidate / "conda-meta" / "pixi").is_file():
            prefix = candidate
    if prefix is None:
        prefix = pixi_env_prefix("somalier")
    if prefix is None or not (prefix / "conda-meta" / "pixi").is_file():
        return None
    bindir = prefix / "bin"
    somalier = bindir / "somalier"
    if not somalier.is_file():
        return None
    try:
        probe = subprocess.run(
            [str(somalier), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (
        bindir
        if probe.returncode in (0, 1)
        and "somalier version:" in (probe.stdout + probe.stderr)
        else None
    )


@pytest.fixture(scope="module", autouse=True)
def _fast_htslib() -> Iterator[None]:
    """Route read-only bcftools/tabix/samtools header queries through libhts (pysam)
    and expose the direct somalier binary on PATH to avoid repeated `pixi run` startup."""
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    bindir = _direct_somalier_bin()
    changed_path = False
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            if bindir is not None:
                current_path = os.environ.get("PATH", "")
                parts = current_path.split(os.pathsep) if current_path else []
                if str(bindir) not in parts:
                    monkeypatch.setenv(
                        "PATH",
                        f"{bindir}{os.pathsep}{current_path}"
                        if current_path
                        else str(bindir),
                    )
                    dependencies.clear_tool_caches()
                    changed_path = True

            monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
            monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
            for mod in list(sys.modules.values()):
                if getattr(mod, "terminate_trees", None) is real_terminate:
                    monkeypatch.setattr(mod, "terminate_trees", _safe_terminate)

            try:
                resolved_tools: dict[str, Path] = {}
                for tool_name in ("bcftools", "tabix", "samtools"):
                    configured = get_tool_path(tool_name)
                    if configured and cacheable_tool(configured):
                        with suppress(OSError):
                            resolved_tools[tool_name] = Path(configured).resolve()
                bcftools_exe = resolved_tools.get("bcftools")
                tabix_exe = resolved_tools.get("tabix")
                samtools_exe = resolved_tools.get("samtools")
                real_spawn = process_registry.ProcessRegistry.spawn
                install_fast_htslib_queries(monkeypatch)
                fast_spawn = process_registry.ProcessRegistry.spawn

                if fast_spawn is not real_spawn or samtools_exe is not None:

                    def _resolve_exe(exe: str) -> Path | None:
                        try:
                            has_sep = (
                                os.sep in exe
                                or "/" in exe
                                or (os.altsep is not None and os.altsep in exe)
                            )
                            candidate = exe if has_sep else shutil.which(exe)
                            if not candidate:
                                return None
                            return Path(candidate).resolve()
                        except OSError:
                            return None

                    def _guarded_spawn(
                        self: process_registry.ProcessRegistry,
                        name: str,
                        cmd: Sequence[str],
                        *,
                        factory: Any = None,
                        **kwargs: Any,
                    ) -> Any:
                        if (
                            not isinstance(cmd, (list, tuple))
                            or len(cmd) < 2
                            or kwargs.get("shell")
                            or "--version" in cmd[1:]
                        ):
                            return real_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                        exe = str(cmd[0])
                        if kwargs.get("env") is not None and not os.path.isabs(exe):
                            return real_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                        resolved = _resolve_exe(exe)
                        if resolved is None:
                            return real_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                        cmd_list = [str(part) for part in cmd]
                        if resolved == bcftools_exe and fast_spawn is not real_spawn:
                            if cmd_list[1] == "view":
                                if len(cmd_list) == 5 and set(cmd_list[2:4]) == {
                                    "-h",
                                    "--no-version",
                                }:
                                    return fast_spawn(
                                        self,
                                        name,
                                        [
                                            cmd_list[0],
                                            "view",
                                            "--no-version",
                                            "-h",
                                            cmd_list[4],
                                        ],
                                        factory=factory,
                                        **kwargs,
                                    )
                                return real_spawn(
                                    self, name, cmd, factory=factory, **kwargs
                                )
                            return fast_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                        if resolved == tabix_exe and fast_spawn is not real_spawn:
                            return fast_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                        pysam_mod = _get_pysam()
                        if (
                            resolved == samtools_exe
                            and pysam_mod is not None
                            and len(cmd_list) == 5
                            and cmd_list[1] == "view"
                            and set(cmd_list[2:4]) == {"-H", "--no-PG"}
                        ):
                            cwd = kwargs.get("cwd")
                            stdin = kwargs.get("stdin")
                            same_cwd = (
                                cwd is None
                                or Path(cwd).resolve() == Path.cwd().resolve()
                            )
                            target = cmd_list[4]
                            if (
                                same_cwd
                                and stdin in (None, subprocess.DEVNULL)
                                and target != "-"
                                and Path(target).is_file()
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam_mod.set_verbosity(0)
                                    try:
                                        with pysam_mod.AlignmentFile(
                                            target, "rb"
                                        ) as af:
                                            header_text = str(af.header)
                                    except (OSError, ValueError):
                                        header_text = None
                                    finally:
                                        pysam_mod.set_verbosity(prev)
                                if header_text is not None:
                                    text = bool(
                                        kwargs.get("text") or kwargs.get("encoding")
                                    )
                                    out_stream, out_data = _deliver_stream(
                                        kwargs.get("stdout"),
                                        header_text,
                                        text=text,
                                        fallback_stream=None,
                                    )
                                    err_target = (
                                        None
                                        if kwargs.get("stderr") == subprocess.STDOUT
                                        else kwargs.get("stderr")
                                    )
                                    err_stream, err_data = _deliver_stream(
                                        err_target,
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
                        return real_spawn(self, name, cmd, factory=factory, **kwargs)

                    monkeypatch.setattr(
                        process_registry.ProcessRegistry, "spawn", _guarded_spawn
                    )

                yield
            finally:
                for mod in list(sys.modules.values()):
                    if getattr(mod, "terminate_trees", None) is _safe_terminate:
                        mod.terminate_trees = real_terminate
    finally:
        if changed_path:
            dependencies.clear_tool_caches()


def _person(rng, sites, male):
    """Two alleles (True = alt) per site; one on chrX and chrY for a male."""
    genotype = {}
    for site in sites:
        haploid = male and site[0] != "chr1"
        genotype[site] = [rng.random() < 0.5 for _ in range(1 if haploid else 2)]
    return genotype


def _son(rng, sites, father, mother):
    genotype = {}
    for site in sites:
        from_mother = rng.choice(mother[site])
        if site[0] == "chr1":
            genotype[site] = [rng.choice(father[site]), from_mother]
        elif site[0] == "chrX":
            genotype[site] = [from_mother]
        else:
            genotype[site] = father[site]
    return genotype


def bgzip_index(plain: str | Path, dest: str | Path | None = None) -> str:
    return bgzip_index_fast(Path(plain), Path(dest) if dest is not None else None)


def _tabix_vcf(vcf: Path) -> None:
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                pysam_mod.tabix_index(str(vcf), preset="vcf", force=True)
            finally:
                pysam_mod.set_verbosity(prev)
        return
    run_command([get_tool_path("tabix"), "-p", "vcf", str(vcf)])


def _build_family(work: Path) -> None:
    rng = random.Random(614)
    seqs = {c: "".join(rng.choices("ACGT", k=n)) for c, n in CONTIGS.items()}
    write_fasta(work / "ref.fa", seqs)
    sites = [
        (c, pos, seqs[c][pos - 1], SWAP[seqs[c][pos - 1]])
        for c, step in STEPS.items()
        for pos in range(1000, CONTIGS[c] - 1000, step)
    ]
    vcf = work / "sites.vcf"
    vcf.write_bytes(
        (
            "##fileformat=VCFv4.2\n"
            '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele frequency">\n'
            + "".join(f"##contig=<ID={c},length={n}>\n" for c, n in CONTIGS.items())
            + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            + "".join(
                f"{c}\t{p}\t.\t{r}\t{a}\t.\tPASS\tAF=0.5\n" for c, p, r, a in sites
            )
        ).encode("utf-8")
    )
    bgzip_index(vcf)
    dad, mom = _person(rng, sites, True), _person(rng, sites, False)
    people = {
        "dad": (True, dad),
        "mom": (False, mom),
        "kid": (True, _son(rng, sites, dad, mom)),
        "stranger": (False, _person(rng, sites, False)),
    }
    pysam_mod = _get_pysam()
    qual = "I" * 50
    contig_ids = {c: idx for idx, c in enumerate(CONTIGS)}
    for name, (male, genotype) in people.items():
        if pysam_mod is not None:
            bam_path = work / f"{name}.bam"
            header_text = (
                "@HD\tVN:1.6\tSO:coordinate\n"
                + "".join(f"@SQ\tSN:{c}\tLN:{n}\n" for c, n in CONTIGS.items())
                + f"@RG\tID:rg\tSM:{name}\n"
            )
            header = pysam_mod.AlignmentHeader.from_text(header_text)
            cigar = ((0, 50),)
            qual_arr = pysam_mod.qualitystring_to_array(qual)
            with _PYSAM_LOCK:
                prev = pysam_mod.set_verbosity(0)
                try:
                    with pysam_mod.AlignmentFile(
                        str(bam_path), "wb", header=header
                    ) as dst:
                        by_contig: dict[str, list[tuple[int, str, str]]] = {
                            c: [] for c in CONTIGS
                        }
                        for i, site in enumerate(sites):
                            contig, pos, _ref, alt = site
                            if contig == "chrY" and not male:
                                continue
                            seq = seqs[contig]
                            alleles = genotype[site]
                            n_alleles = len(alleles)
                            bucket = by_contig[contig]
                            for j in range(10 * n_alleles):
                                start = pos - rng.randint(5, 45)
                                if alleles[j % n_alleles]:
                                    read = f"{seq[start - 1 : pos - 1]}{alt}{seq[pos : start + 49]}"
                                else:
                                    read = seq[start - 1 : start + 49]
                                bucket.append((start - 1, f"r{i}_{j}", read))
                        for contig, bucket in by_contig.items():
                            bucket.sort(key=lambda item: item[0])
                            ref_id = contig_ids[contig]
                            for pos0, qname, read in bucket:
                                rec = pysam_mod.AlignedSegment(header)
                                rec.query_name = qname
                                rec.flag = 0
                                rec.reference_id = ref_id
                                rec.reference_start = pos0
                                rec.mapping_quality = 60
                                rec.cigar = cigar
                                rec.query_sequence = read
                                rec.query_qualities = qual_arr
                                rec.set_tag("RG", "rg")
                                dst.write(rec)
                    pysam_mod.index(str(bam_path))
                finally:
                    pysam_mod.set_verbosity(prev)
            continue
        lines = ["@HD\tVN:1.6\tSO:unsorted"]
        lines += [f"@SQ\tSN:{c}\tLN:{n}" for c, n in CONTIGS.items()]
        lines.append(f"@RG\tID:rg\tSM:{name}")
        for i, site in enumerate(sites):
            contig, pos, _ref, alt = site
            if contig == "chrY" and not male:
                continue
            seq = seqs[contig]
            alleles = genotype[site]
            n_alleles = len(alleles)
            for j in range(10 * n_alleles):
                start = pos - rng.randint(5, 45)
                if alleles[j % n_alleles]:
                    read = f"{seq[start - 1 : pos - 1]}{alt}{seq[pos : start + 49]}"
                else:
                    read = seq[start - 1 : start + 49]
                lines.append(
                    f"r{i}_{j}\t0\t{contig}\t{start}\t60\t50M\t*\t0\t0\t"
                    f"{read}\t{qual}\tRG:Z:rg"
                )
        sam_to_bam(lines, work / f"{name}.bam")
        (work / f"{name}.sam").unlink()


@pytest.fixture(scope="module")
def family(tmp_path_factory):
    """ref.fa, sites.vcf.gz and dad/mom/kid/stranger .bam (SM = file stem)."""
    template = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "somalier-family"),
        b"somalier-family-v1",
        source_files=(_THIS_FILE,),
        tools=(
            get_tool_path("samtools") or "samtools",
            get_tool_path("bgzip") or "bgzip",
            get_tool_path("tabix") or "tabix",
        ),
        names=_FAMILY_FILES,
        build=_build_family,
    )
    work = tmp_path_factory.mktemp("family")
    for fname in _FAMILY_FILES:
        shutil.copy2(template / fname, work / fname)
    return work


@pytest.fixture(scope="module")
def _family_sketches(family: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Real somalier sketches for dad/mom/kid/stranger, cached per session."""

    def build(root: Path) -> None:
        run_dir = root / "_run"
        inputs_dir = run_dir / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)
        bams: list[Path] = []
        for person in ("dad", "mom", "kid", "stranger"):
            bam = inputs_dir / f"{person}.bam"
            shutil.copy2(family / f"{person}.bam", bam)
            shutil.copy2(family / f"{person}.bam.bai", inputs_dir / f"{person}.bam.bai")
            bams.append(bam)
        result = _relate(family, run_dir / "out", *bams)
        sketch_outputs = [
            Path(output.path)
            for output in result.outputs
            if output.role == "somalier_sketch"
        ]
        expected_sketch_dir = (run_dir / "out" / "somalier").resolve()
        assert all(
            src.resolve().parent == expected_sketch_dir for src in sketch_outputs
        )
        sketch_names = [src.name for src in sketch_outputs]
        assert len(sketch_names) == len(set(sketch_names))
        assert set(sketch_names) == set(_SKETCH_FILES)
        for src in sketch_outputs:
            shutil.copy2(src, root / src.name)
        shutil.rmtree(run_dir)

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "somalier-sketches"),
        b"somalier-sketches-v1",
        source_files=(_THIS_FILE,),
        tools=(
            get_tool_path("somalier") or "somalier",
            get_tool_path("samtools") or "samtools",
            get_tool_path("bcftools") or "bcftools",
        ),
        names=_SKETCH_FILES,
        build=build,
    )


def _copy_sketches(sketches_dir: Path, dest: Path, *names: str) -> dict[str, Path]:
    dest.mkdir(parents=True, exist_ok=True)
    copied: dict[str, Path] = {}
    for name in names:
        target = dest / f"{name}.somalier"
        shutil.copy2(sketches_dir / f"{name}.somalier", target)
        copied[name] = target
    return copied


@pytest.fixture(scope="module")
def _dad_variants_template(
    family: Path, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Cached variant-only VCF for dad (bcftools mpileup | call -mv)."""

    def build(root: Path) -> None:
        _variants_vcf(family, root, "dad")

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "somalier-dad-variants"),
        b"somalier-dad-variants-v1",
        source_files=(_THIS_FILE,),
        tools=(
            get_tool_path("bcftools") or "bcftools",
            get_tool_path("tabix") or "tabix",
        ),
        names=("dad.vcf.gz", "dad.vcf.gz.tbi"),
        build=build,
    )


def _copy_dad_variants(template: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    vcf = folder / "dad.vcf.gz"
    shutil.copy2(template / "dad.vcf.gz", vcf)
    shutil.copy2(template / "dad.vcf.gz.tbi", folder / "dad.vcf.gz.tbi")
    return vcf


def _relate(family, outdir, *inputs, **params):
    params.setdefault("sites", family / "sites.vcf.gz")
    return api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=tuple(family / i if isinstance(i, str) else i for i in inputs),
            ref=family / "ref.fa",
            outdir=outdir,
            ancestry=False,
            **params,
        )
    )


def _table(path):
    header, *rows = Path(path).read_text(encoding="utf-8").splitlines()
    names = header.split("\t")
    return [dict(zip(names, row.split("\t"), strict=True)) for row in rows]


def _output(result, role):
    [path] = [o.path for o in result.outputs if o.role == role]
    return path


def _pairs(result):
    rows = _table(_output(result, "relate_pairs"))
    return {frozenset((r["sample_a"], r["sample_b"])): r for r in rows}


@needs_somalier
def test_trio_relatedness_and_sex(family, tmp_path):
    """#614: parents and child are ~0.5 related, the parents ~0; sexes match."""
    result = _relate(family, tmp_path, "dad.bam", "mom.bam", "kid.bam", "stranger.bam")

    pairs = _pairs(result)
    for parent in ("dad", "mom"):
        pair = pairs[frozenset((parent, "kid"))]
        assert float(pair["relatedness"]) == pytest.approx(0.5, abs=0.1)
        assert pair["relationship"] == "parent-child"
    assert abs(float(pairs[frozenset(("dad", "mom"))]["relatedness"])) < 0.1
    assert pairs[frozenset(("kid", "stranger"))]["relationship"] == "unrelated"
    sexes = {r["sample"]: r["sex"] for r in _table(_output(result, "relate_samples"))}
    assert sexes == {
        "dad": "Male",
        "mom": "Female",
        "kid": "Male",
        "stranger": "Female",
    }
    assert result.metrics["related_pairs"] == 2
    assert result.metrics["flagged_pairs"] == 0
    assert not result.warnings
    assert (tmp_path / "relate.html").is_file()
    assert {
        Path(o.path).name for o in result.outputs if o.role == "somalier_sketch"
    } == {
        "dad.somalier",
        "mom.somalier",
        "kid.somalier",
        "stranger.somalier",
    }


@needs_somalier
def test_a_swapped_parent_is_flagged_against_the_pedigree(
    family, _family_sketches, tmp_path
):
    """#614: a pedigree naming the stranger as the mother flags that pair, and
    her sex if the pedigree says male."""
    sketches = _copy_sketches(
        _family_sketches, tmp_path / "a", "dad", "stranger", "kid"
    )
    ped = tmp_path / "trio.ped"
    # Space-separated, as PLINK writes .fam files.
    ped.write_text(
        "fam dad 0 0 1 -9\nfam stranger 0 0 1 -9\nfam kid dad stranger 1 -9\n",
        encoding="utf-8",
    )

    result = _relate(
        family,
        tmp_path / "b",
        *(sketches[n] for n in ("dad", "stranger", "kid")),
        ped=ped,
    )

    codes = {
        (w.code, w.details.get("sample_b") or w.details.get("sample"))
        for w in result.warnings
    }
    assert ("relationship_mismatch", "stranger") in codes or (
        "relationship_mismatch",
        "kid",
    ) in codes
    assert ("ped_sex_mismatch", "stranger") in codes
    pairs = _pairs(result)
    assert pairs[frozenset(("kid", "stranger"))]["flagged"] == "true"
    assert pairs[frozenset(("dad", "kid"))]["flagged"] == "false"


@needs_somalier
def test_the_same_person_twice_is_flagged(family, _family_sketches, tmp_path):
    """#614: two kits of one person are reported as the same person, even with
    the same sample name in both."""
    copy = tmp_path / "dad_kit2.bam"
    shutil.copy2(family / "dad.bam", copy)
    shutil.copy2(family / "dad.bam.bai", Path(f"{copy}.bai"))
    mom = _copy_sketches(_family_sketches, tmp_path / "sk", "mom")["mom"]

    result = _relate(family, tmp_path / "out", "dad.bam", copy, mom)

    [warning] = [w for w in result.warnings if w.code == "same_person"]
    pair = {warning.details["sample_a"], warning.details["sample_b"]}
    assert pair == {"dad_dad", "dad_kit2_dad"}
    assert warning.details["relatedness"] > 0.9


@needs_somalier
def test_a_sex_override_that_the_reads_contradict_is_flagged(
    family, _family_sketches, tmp_path
):
    """#614: the somalier sex is recorded beside the sample's sex, and a
    disagreement is a warning without the values (#1726)."""
    folder = tmp_path / "me"
    folder.mkdir()
    for suffix in ("", ".bai"):
        shutil.copy2(family / f"dad.bam{suffix}", folder / f"dad.bam{suffix}")
    bam = folder / "dad.bam"
    api.library.facts_set(api.LibraryFactsSetParams(input=bam, sex="Female"))
    mom = _copy_sketches(_family_sketches, tmp_path / "sk", "mom")["mom"]

    result = _relate(family, tmp_path / "out", bam, mom)

    [warning] = [w for w in result.warnings if w.code == "sex_mismatch"]
    assert warning.details == {
        "sample": "dad",
        "file": str(bam),
        "inferred": "Male",
        "recorded": "Female",
    }
    assert all(value not in warning.message for value in ("dad", "Male", "Female"))
    shown = api.library.facts_show(api.LibraryFactsShowParams(input=bam)).details
    assert "somalier_sex" in str(shown) and "Male" in str(shown)


def _variants_vcf(family, folder, name):
    """A provider-style VCF of the person's variants only (bcftools call -v)."""
    vcf = folder / f"{name}.vcf.gz"
    bcftools = get_tool_path("bcftools")
    run_pipeline(
        [
            [
                bcftools,
                "mpileup",
                "-f",
                str(family / "ref.fa"),
                "-T",
                str(family / "sites.vcf.gz"),
                "-a",
                "AD,DP",
                "-Ou",
                str(family / f"{name}.bam"),
            ],
            [bcftools, "call", "-mv", "-Oz", "-o", str(vcf)],
        ],
        description=f"Calling variants for {name}",
    )
    _tabix_vcf(vcf)
    return vcf


def _relatedness(result, a, b):
    return float(_pairs(result)[frozenset((a, b))]["relatedness"])


@needs_somalier
def test_variant_only_vcfs_relate_and_their_sketches_reuse_the_same(
    family, _dad_variants_template, tmp_path
):
    """#614 review: a VCF lists only variants, so its missing sites are
    hom-ref; a sketch reused from that run gives the same relatedness."""
    vcfs = [
        _copy_dad_variants(_dad_variants_template, tmp_path),
        *(_variants_vcf(family, tmp_path, n) for n in ("kid", "stranger")),
    ]

    first = _relate(family, tmp_path / "vcf", *vcfs)
    sketches = [o.path for o in first.outputs if o.role == "somalier_sketch"]
    again = _relate(family, tmp_path / "again", *map(Path, sketches))

    assert _relatedness(first, "dad", "kid") == pytest.approx(0.5, abs=0.1)
    assert _pairs(first)[frozenset(("dad", "kid"))]["relationship"] == "parent-child"
    assert abs(_relatedness(first, "kid", "stranger")) < 0.1
    for pair in (("dad", "kid"), ("kid", "stranger"), ("dad", "stranger")):
        assert _relatedness(again, *pair) == _relatedness(first, *pair)
    sexes = {r["sample"]: r["sex"] for r in _table(_output(first, "relate_samples"))}
    assert sexes == {"dad": "Male", "kid": "Male", "stranger": "Female"}


@needs_somalier
def test_1630_a_vcf_and_a_bam_relate_with_lowercase_sites(
    family, _dad_variants_template, tmp_path
):
    """Lowercase --sites alleles must not drop genotypes from the parent's VCF."""
    vcf = _copy_dad_variants(_dad_variants_template, tmp_path)
    sites = tmp_path / "lowercase.vcf"
    alleles = r"(?<=\t\.\t)[ACGT]\t[ACGT](?=\t)"
    with gzip.open(family / "sites.vcf.gz", "rt", encoding="utf-8") as source:
        sites.write_bytes(re.sub(alleles, lambda m: m[0].lower(), source.read()).encode("utf-8"))  # fmt: skip
    result = _relate(family, tmp_path / "out", vcf, "kid.bam", "stranger.bam", sites=Path(bgzip_index(sites)))  # fmt: skip

    assert _relatedness(result, "dad", "kid") == pytest.approx(0.5, abs=0.1)
    assert abs(_relatedness(result, "dad", "stranger")) < 0.1


@needs_somalier
def test_a_renamed_sketch_keeps_its_sample(family, _family_sketches, tmp_path):
    """#614 review: a .somalier file renamed by its user is matched by the
    sample inside it: the PED warning still applies, without values (#1726)."""
    sketches = _copy_sketches(_family_sketches, tmp_path / "a", "dad", "kid")
    renamed = tmp_path / "from-uncle-bob.somalier"
    shutil.copy2(sketches["dad"], renamed)
    ped = tmp_path / "f.ped"
    ped.write_text("f dad 0 0 2 -9\nf kid dad 0 1 -9\n", encoding="utf-8")

    result = _relate(family, tmp_path / "b", renamed, sketches["kid"], ped=ped)

    rows = {r["sample"]: r for r in _table(_output(result, "relate_samples"))}
    assert rows["dad"]["sex"] == "Male"
    assert rows["dad"]["input"] == str(renamed)
    (warning,) = [w for w in result.warnings if w.code == "ped_sex_mismatch"]
    assert warning.details["sample"] == "dad"
    assert all(value not in warning.message for value in ("dad", "Male", "Female"))
    assert _pairs(result)[frozenset(("dad", "kid"))]["expected_relatedness"] == "0.500"


@needs_somalier
def test_sketches_from_a_run_put_results_beside_it(family, _family_sketches, tmp_path):
    """#614 review: rerunning on <run>/somalier/*.somalier writes into <run>,
    not <run>/somalier."""
    _copy_sketches(_family_sketches, tmp_path / "somalier", "dad", "kid")
    sketches = sorted((tmp_path / "somalier").glob("*.somalier"))

    result = api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=tuple(sketches), sites=family / "sites.vcf.gz", ancestry=False
        )
    )

    assert Path(_output(result, "relate_pairs")).parent == tmp_path
    assert not (tmp_path / "somalier" / "relate.pairs.tsv").exists()
    assert not (tmp_path / "somalier" / "somalier").exists()


@needs_somalier
def test_ancestry_without_the_1kg_sketches_says_how_to_install_them(family, tmp_path):
    result = api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=(family / "dad.bam",),
            ref=family / "ref.fa",
            outdir=tmp_path,
            ancestry=True,
        ),
        check=False,
    )
    assert result.status == "failed"
    assert "data get somalier" in result.error.message


def test_windows_is_refused_with_a_reason(tmp_path, monkeypatch):
    bam = tmp_path / "dad.bam"
    bam.touch()
    monkeypatch.setattr(sys, "platform", "win32")
    result = api.ancestry.relate(
        api.AncestryRelateParams(inputs=(bam,), outdir=tmp_path),
        check=False,
    )
    assert result.status == "failed"
    assert "not available on Windows" in result.error.message


# --- data get somalier: pinned downloads (the network is faked) ----------------


@pytest.fixture
def fake_somalier_downloads(monkeypatch):
    """Serve stand-ins for the sites, labels and the sketch archive, pinned to
    their digests. Call it, optionally with extra archive members."""
    monkeypatch.setattr(somalier_resources, "SKETCH_COUNT", 3)
    payloads = {}

    def serve(extra=None):
        members = {f"1kg-somalier/S{i}.somalier": b"sketch" for i in range(3)}
        members.update(extra or {})
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))

        def pin(resource, data):
            payloads[resource.url] = data
            digest = hashlib.sha256(data).hexdigest()
            return somalier_resources.Resource(resource.name, resource.url, digest)

        sites = {
            k: pin(r, r.name.encode()) for k, r in somalier_resources.SITES.items()
        }
        labels = somalier_resources.LABELS
        monkeypatch.setattr(somalier_resources, "SITES", sites)
        monkeypatch.setattr(somalier_resources, "LABELS", pin(labels, b"labels"))
        sketches = pin(somalier_resources.SKETCHES, buffer.getvalue())
        monkeypatch.setattr(somalier_resources, "SKETCHES", sketches)
        content = {
            name.rpartition("/")[2]: hashlib.sha256(data).hexdigest()
            for name, data in members.items()
        }
        monkeypatch.setattr(
            somalier_resources,
            "SKETCHES_CONTENT_SHA256",
            somalier_resources.content_digest(content),
        )

    def fetch(url, dest, *args, expected_sha256=None, **kwargs):
        data = payloads[url]
        if hashlib.sha256(data).hexdigest() != expected_sha256:
            return False
        Path(dest).write_bytes(data)
        return True

    monkeypatch.setattr(somalier_resources, "download_file", fetch)
    return serve


def test_ref_somalier_installs_and_deletes(tmp_path, fake_somalier_downloads):
    fake_somalier_downloads()
    result = api.data.get(api.DataGetParams(dataset="somalier", ref=tmp_path))

    folder = tmp_path / "somalier"
    assert (folder / "sites.hg38.vcf.gz").is_file()
    assert sorted(p.name for p in (folder / "1kg-somalier").glob("*.somalier")) == [
        "S0.somalier",
        "S1.somalier",
        "S2.somalier",
    ]
    assert not (folder / "1kg.somalier.tar.gz").exists()
    assert {o.role for o in result.outputs} == {"reference_resource"}
    labels, sketches = somalier_resources.require_ancestry(str(tmp_path))
    assert labels.is_file() and len(sketches) == 3

    api.data.remove(api.DataRemoveParams(dataset="somalier", ref=tmp_path))
    assert not folder.exists()


def test_ref_somalier_refuses_an_archive_with_paths_outside(
    tmp_path, fake_somalier_downloads
):
    fake_somalier_downloads({"1kg-somalier/../../escape.somalier": b"x"})
    result = api.data.get(
        api.DataGetParams(dataset="somalier", ref=tmp_path), check=False
    )

    assert result.status == "failed"
    assert "Unexpected entry" in result.error.message
    assert not (tmp_path / "escape.somalier").exists()
    assert not (tmp_path / "somalier" / "1kg-somalier").exists()


def test_a_modified_sites_file_is_refused(tmp_path, fake_somalier_downloads):
    fake_somalier_downloads()
    api.data.get(api.DataGetParams(dataset="somalier", ref=tmp_path))
    sites = tmp_path / "somalier" / "sites.hg38.vcf.gz"
    sites.write_bytes(b"tampered")
    resource = somalier_resources.SITES["hg38", True]

    with pytest.raises(WGSExtractError, match="SHA256 mismatch"):
        somalier_resources.require(str(tmp_path), resource)


def test_a_changed_1kg_sketch_is_refused(tmp_path, fake_somalier_downloads):
    """#614 review: the labelled sketches are checked on every use."""
    fake_somalier_downloads()
    api.data.get(api.DataGetParams(dataset="somalier", ref=tmp_path))
    somalier_resources.require_ancestry(str(tmp_path))
    (tmp_path / "somalier" / "1kg-somalier" / "S1.somalier").write_bytes(b"changed")

    with pytest.raises(WGSExtractError, match="changed file, S1.somalier"):
        somalier_resources.require_ancestry(str(tmp_path))


def test_deps_check_says_somalier_is_unavailable_on_windows(monkeypatch):
    """#614: on Windows, tools check lists somalier as not built for it."""
    from wgsextract_cli.core.tool_catalog import platform_unavailable_tools

    assert "somalier" not in platform_unavailable_tools()
    monkeypatch.setattr(sys, "platform", "win32")
    assert "somalier" in platform_unavailable_tools()


# --- review of 160a0850: VCF coverage, names and publishing ----------------


def _region_vcf(
    family, folder, name, region, out_name, *, full_vcf: Path | None = None
):
    """A provider VCF of ``name``'s variants in ``region`` only."""
    if full_vcf is None:
        (folder / "full").mkdir(exist_ok=True)
        full = _variants_vcf(family, folder / "full", name)
    else:
        full = full_vcf
    vcf = folder / out_name
    bcftools = get_tool_path("bcftools")
    run_command([bcftools, "view", "-r", region, "-Oz", "-o", str(vcf), str(full)])
    run_command([get_tool_path("tabix"), "-p", "vcf", str(vcf)])
    return vcf


@needs_somalier
def test_a_one_region_vcf_is_not_filled_and_claims_no_relationship(
    family, _dad_variants_template, tmp_path
):
    """#614 re-review: a VCF of one region against the same person's and the
    son's genome BAMs: its missing sites aren't made hom-ref, no relationship
    is claimed from its called sites, and it is warned about."""
    full_dad = _copy_dad_variants(_dad_variants_template, tmp_path / "full")
    vcf = _region_vcf(
        family, tmp_path, "dad", "chr1:1-60000", "dad_part.vcf.gz", full_vcf=full_dad
    )

    result = _relate(family, tmp_path / "out", vcf, "dad.bam", "kid.bam")

    [warning] = [w for w in result.warnings if w.code == "vcf_called_sites_only"]
    assert warning.details["sample"] == "dad_part_dad"
    assert warning.details["site_ratio"] < 0.3
    pairs = _pairs(result)
    for other in ("dad_dad", "kid"):
        pair = pairs[frozenset(("dad_part_dad", other))]
        assert pair["relationship"] in ("too few shared sites", UNCERTAIN)
        assert pair["flagged"] == "false"
    assert not [w for w in result.warnings if w.code == "same_person"]
    rows = {r["sample"]: r for r in _table(_output(result, "relate_samples"))}
    assert rows["dad_part_dad"]["called_sites_only"] == "true"
    assert rows["dad_dad"]["called_sites_only"] == "false"


@needs_somalier
def test_a_gvcf_is_refused(family, tmp_path):
    """#614 re-review: gVCF no-call blocks can't be told from reference."""
    gvcf = tmp_path / "dad.g.vcf.gz"
    bcftools = get_tool_path("bcftools")
    run_pipeline(
        [
            [
                bcftools,
                "mpileup",
                "-r",
                "chr1:1-10000",
                "-f",
                str(family / "ref.fa"),
                "-a",
                "AD,DP",
                "-Ou",
                str(family / "dad.bam"),
            ],
            [bcftools, "call", "-m", "--gvcf", "0", "-Oz", "-o", str(gvcf)],
        ],
        description="Building dad gVCF",
    )
    _tabix_vcf(gvcf)

    result = api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=(gvcf,),
            ref=family / "ref.fa",
            outdir=tmp_path / "out",
            sites=family / "sites.vcf.gz",
            ancestry=False,
        ),
        check=False,
    )

    assert result.status == "failed"
    assert "gVCF" in result.error.message


@needs_somalier
def test_another_record_at_a_site_doesnt_hide_its_snp(
    family, _family_sketches, _dad_variants_template, tmp_path
):
    """#614 re-review: a second record at a site's position (another ALT,
    as in split multiallelics) doesn't replace the record of the site's SNP."""
    vcf = _copy_dad_variants(_dad_variants_template, tmp_path)
    kid = _copy_sketches(_family_sketches, tmp_path / "sk", "kid")["kid"]
    plain = tmp_path / "decoyed.vcf"
    lines = []
    with gzip.open(vcf, "rt", encoding="utf-8") as source:
        text = source.read()
    for line in text.splitlines():
        if line.startswith("#"):
            lines.append(line)
            continue
        fields = line.split("\t")
        lines.append(line)
        decoy = [c for c in "ACGT" if c not in (fields[3], fields[4])][0]
        lines.append(
            "\t".join(
                [
                    *fields[:4],
                    decoy,
                    *fields[5:9],
                    "0/0:30,0" if fields[8] == "GT:AD" else fields[9],
                ]
            )
        )
    plain.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    decoyed = bgzip_index(plain)

    first = _relate(family, tmp_path / "a", vcf, kid)
    second = _relate(family, tmp_path / "b", decoyed, kid)

    assert _relatedness(second, "dad", "kid") == _relatedness(first, "dad", "kid")
    assert not [w for w in second.warnings if w.code == "vcf_called_sites_only"]


@needs_somalier
def test_a_bam_of_a_sketched_sample_is_compared_with_the_sketch(
    family, _family_sketches, tmp_path
):
    """#614 review: a second kit of a person whose sketch is given is
    prefixed rather than refused, and found to be the same person."""
    dad = _copy_sketches(_family_sketches, tmp_path / "a", "dad")["dad"]

    result = _relate(family, tmp_path / "b", dad, "dad.bam")

    [warning] = [w for w in result.warnings if w.code == "same_person"]
    assert {warning.details["sample_a"], warning.details["sample_b"]} == {
        "dad",
        "dad_dad",
    }


def _reheader(family, tmp_path, name, rg_lines):
    """dad.bam with its @RG lines replaced by ``rg_lines``."""
    src_bam = family / "dad.bam"
    bam = tmp_path / name
    pysam_mod = _get_pysam()
    if pysam_mod is not None:
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(str(src_bam), "rb") as src:
                    kept = [
                        line
                        for line in str(src.header).splitlines()
                        if not line.startswith("@RG")
                    ]
                    new_header = pysam_mod.AlignmentHeader.from_text(
                        "\n".join([*kept, *rg_lines]) + "\n"
                    )
                    with pysam_mod.AlignmentFile(
                        str(bam), "wb", header=new_header
                    ) as dst:
                        for rec in src:
                            dst.write(rec)
                pysam_mod.index(str(bam))
            finally:
                pysam_mod.set_verbosity(prev)
        return bam
    samtools = get_tool_path("samtools")
    header = run_command(
        [samtools, "view", "-H", str(src_bam)], capture_output=True
    ).stdout
    kept = [line for line in header.splitlines() if not line.startswith("@RG")]
    (tmp_path / "h.sam").write_bytes(("\n".join([*kept, *rg_lines]) + "\n").encode("utf-8"))  # fmt: skip
    with open(bam, "wb") as out:
        run_command(
            [samtools, "reheader", str(tmp_path / "h.sam"), str(src_bam)],
            stdout=out,
        )
    run_command([samtools, "index", str(bam)])
    return bam


@needs_somalier
def test_a_bam_without_a_sample_name_is_named_after_its_file(
    family, _family_sketches, tmp_path
):
    """#614 review: somalier is told the name chosen for a BAM without SM."""
    bam = _reheader(family, tmp_path, "nameless.bam", ["@RG\tID:rg"])
    kid = _copy_sketches(_family_sketches, tmp_path / "sk", "kid")["kid"]

    result = _relate(family, tmp_path / "out", bam, kid)

    assert (
        _pairs(result)[frozenset(("nameless", "kid"))]["relationship"] == "parent-child"
    )


@needs_somalier
@pytest.mark.parametrize(
    ("rg_lines", "message"),
    [
        (["@RG\tID:rg\tSM:a", "@RG\tID:rg2\tSM:b"], "several samples"),
        (["@RG\tID:rg\tSM:../../escape"], "path separators"),
    ],
)
def test_ambiguous_or_unsafe_sample_names_are_refused(
    family, tmp_path, rg_lines, message
):
    """#614 review: a BAM of several samples, or a sample name that would
    place somalier's sketch file elsewhere, is refused before sketching."""
    bam = _reheader(family, tmp_path, "odd.bam", rg_lines)

    result = api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=(bam,),
            ref=family / "ref.fa",
            outdir=tmp_path / "out",
            sites=family / "sites.vcf.gz",
            ancestry=False,
        ),
        check=False,
    )

    assert result.status == "failed"
    assert message in result.error.message
    assert not list(tmp_path.rglob("escape.somalier"))


@needs_somalier
def test_sketches_swapped_by_name_are_refused_before_any_is_overwritten(
    family, _family_sketches, tmp_path
):
    """#614 review: one.somalier holding sample two and two.somalier holding
    one would overwrite each other in somalier/."""
    sketches = _copy_sketches(_family_sketches, tmp_path / "a", "dad", "kid")
    folder = tmp_path / "run" / "somalier"
    folder.mkdir(parents=True)
    shutil.copy2(sketches["dad"], folder / "kid.somalier")
    shutil.copy2(sketches["kid"], folder / "dad.somalier")
    before = {p.name: p.read_bytes() for p in folder.iterdir()}

    result = api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=tuple(sorted(folder.iterdir())),
            sites=family / "sites.vcf.gz",
            ancestry=False,
        ),
        check=False,
    )

    assert result.status == "failed"
    assert "would be saved as" in result.error.message
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


def test_ancestry_with_custom_sites_is_refused(tmp_path):
    """#614 review: the 1000 Genomes sketches are of somalier's own sites."""
    bam = tmp_path / "dad.bam"
    sites = tmp_path / "sites.vcf.gz"
    bam.touch()
    sites.touch()
    result = api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=(bam,),
            outdir=tmp_path,
            sites=sites,
            ancestry=True,
        ),
        check=False,
    )

    assert result.status == "failed"
    assert "--sites" in result.error.message


def test_a_few_chrx_calls_dont_decide_the_sex():
    """#614 review: one chrX call isn't enough to call the sex."""
    sparse = {
        "X_hom_ref": "0",
        "X_het": "1",
        "X_hom_alt": "0",
        "gt_depth_mean": "30",
        "Y_depth_mean": "0",
    }
    assert infer_sex(sparse) == ("Unknown", "low")


def _with_header(vcf, out, old, new):
    """``vcf`` with one header line changed, bgzipped and indexed."""
    with gzip.open(vcf, "rt", encoding="utf-8") as source:
        text = source.read()
    assert old in text
    plain = out.with_suffix("")
    plain.write_bytes(text.replace(old, new, 1).encode("utf-8"))
    return bgzip_index(plain, out)


@needs_somalier
def test_an_exome_like_vcf_is_not_filled(
    family, _family_sketches, _dad_variants_template, tmp_path
):
    """#614 final review: an exome VCF reaches somalier's (exome-friendly)
    sites but has few records across the genome; its missing sites aren't
    made hom-ref and its pairs are uncertain."""
    vcf = _copy_dad_variants(_dad_variants_template, tmp_path)
    kid = _copy_sketches(_family_sketches, tmp_path / "sk", "kid")["kid"]
    # The same calls in a genome whose chr1 is human-sized: ~6 records/Mb.
    exome = _with_header(
        vcf,
        tmp_path / "dad_exome.vcf.gz",
        "##contig=<ID=chr1,length=400000>",
        "##contig=<ID=chr1,length=248956422>",
    )

    result = _relate(family, tmp_path / "out", exome, kid)

    [warning] = [w for w in result.warnings if w.code == "vcf_called_sites_only"]
    assert warning.details["records_per_mb"] < 100
    assert warning.details["site_ratio"] > 0.8
    pair = _pairs(result)[frozenset(("dad", "kid"))]
    assert pair["relationship"] == UNCERTAIN


@needs_somalier
def test_an_all_sites_vcf_keeps_its_calls_without_a_warning(
    family, _family_sketches, tmp_path
):
    """#614 final review: an all-sites VCF (hom-ref calls written out) isn't
    filled, but its hom-ref calls are real: no called-sites-only warning, and
    its pairs aren't labelled uncertain."""
    vcf = tmp_path / "dad_all.vcf.gz"
    bcftools = get_tool_path("bcftools")
    run_pipeline(
        [
            [
                bcftools,
                "mpileup",
                "-f",
                str(family / "ref.fa"),
                "-T",
                str(family / "sites.vcf.gz"),
                "-a",
                "AD,DP",
                "-Ou",
                str(family / "dad.bam"),
            ],
            [bcftools, "call", "-m", "-Oz", "-o", str(vcf)],
        ],
        description="Calling all sites for dad",
    )
    _tabix_vcf(vcf)
    sketches = _copy_sketches(_family_sketches, tmp_path / "sk", "kid", "stranger")

    result = _relate(
        family, tmp_path / "out", vcf, sketches["kid"], sketches["stranger"]
    )

    assert not [w for w in result.warnings if w.code == "vcf_called_sites_only"]
    rows = {r["sample"]: r for r in _table(_output(result, "relate_samples"))}
    assert rows["dad"]["called_sites_only"] == "false"
    assert _pairs(result)[frozenset(("dad", "kid"))]["relationship"] == "parent-child"
    assert _pairs(result)[frozenset(("dad", "stranger"))]["relationship"] == "unrelated"


def test_relate_fills_only_absent_sites_not_incompatible_alleles(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.commands.ancestry import _relate_vcf

    header = "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
    sites = tmp_path / "panel.vcf"
    sites.write_text(
        header
        + '##INFO=<ID=AF,Number=A,Type=Float,Description="AF">\n'
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(f"chr1\t{pos}\t.\tA\tG\t.\tPASS\tAF=0.1\n" for pos in (10, 20, 30)),
        encoding="utf-8",
    )
    vcf = tmp_path / "sample.vcf"
    header += (
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
    )
    vcf.write_text(
        header + "chr1\t10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n"
        "chr1\t20\t.\tA\tC\t.\tPASS\t.\tGT\t1/1\n",
        encoding="utf-8",
    )
    output, coverage = _relate_vcf.prepare(
        bgzip_index(vcf), header, bgzip_index(sites), tmp_path, ["S1"]
    )
    assert coverage[0].filled
    with gzip.open(output, "rt", encoding="utf-8") as stream:
        rows = (line.split() for line in stream if not line.startswith("#"))
        calls = {row[1]: row[9] for row in rows}
    assert calls["30"].startswith("0/0:")
    assert "20" not in calls


def test_2639_relate_vcf_preserves_dp1_heterozygous_call(tmp_path: Path) -> None:
    """#2639: DP=1 (or single-read AD) 0/1 genotypes must stay 0/1 with non-zero
    allele counts rather than rounding down to 0/0:0,0."""
    from wgsextract_cli.commands.ancestry import _relate_vcf

    sites_vcf = tmp_path / "sites.vcf"
    sites_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##INFO=<ID=AF,Number=A,Type=Float,Description="AF">\n'
        "##contig=<ID=chr1,length=10000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t.\tPASS\tAF=0.5\n"
        "chr1\t200\t.\tC\tT\t.\tPASS\tAF=0.5\n"
        "chr1\t300\t.\tG\tA\t.\tPASS\tAF=0.5\n"
        "chr1\t400\t.\tT\tC\t.\tPASS\tAF=0.5\n",
        encoding="utf-8",
    )
    sites_gz = bgzip_index(sites_vcf)

    sample_vcf = tmp_path / "sample.vcf"
    sample_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=10000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="GT">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="AD">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="DP">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t100\t.\tA\tG\t30\tPASS\t.\tGT:AD:DP\t0/1:.:1\n"
        "chr1\t200\t.\tC\tT\t30\tPASS\t.\tGT:AD:DP\t0/1:1,0:1\n"
        "chr1\t300\t.\tG\tA\t30\tPASS\t.\tGT:AD:DP\t0/0:1,0:1\n"
        "chr1\t400\t.\tT\tC\t30\tPASS\t.\tGT:AD:DP\t1/1:0,1:1\n",
        encoding="utf-8",
    )
    sample_gz = bgzip_index(sample_vcf)
    header = run_command(
        [get_tool_path("bcftools"), "view", "-h", sample_gz], capture_output=True
    ).stdout

    out_gz, coverage = _relate_vcf.prepare(
        sample_gz, header, sites_gz, tmp_path, ["S1"]
    )
    with gzip.open(out_gz, "rt", encoding="utf-8") as stream:
        rows = [
            line.rstrip("\n").split("\t") for line in stream if not line.startswith("#")
        ]
    by_pos = {row[1]: row[9] for row in rows}
    assert by_pos == {
        "100": "0/1:1,1",
        "200": "0/1:1,1",
        "300": "0/0:1,0",
        "400": "1/1:0,1",
    }
    # Both DP=1 hets plus the 1/1 hom-alt count as non-reference sites (3 / 3.0 expected = 1.0).
    assert coverage[0].ratio == pytest.approx(1.0)


def test_concurrent_somalier_installations_share_one_library(
    tmp_path, fake_somalier_downloads, monkeypatch
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    fake_somalier_downloads()
    opening = threading.Barrier(2)
    real_open = tarfile.open

    def open_archive(*args, **kwargs):
        archive = real_open(*args, **kwargs)
        try:
            opening.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            pass  # A serialized second install reuses the first installation.
        return archive

    monkeypatch.setattr(tarfile, "open", open_archive)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(somalier_resources.install, str(tmp_path)) for _ in range(2)
        ]
        installed = [job.result(timeout=10) for job in jobs]
    assert installed[0] == installed[1]
    _, sketches = somalier_resources.require_ancestry(str(tmp_path))
    assert len(sketches) == 3


@pytest.mark.parametrize("cancel_wait", [False, True])
def test_somalier_install_waits_for_slow_owner_and_honors_cancellation(
    tmp_path, fake_somalier_downloads, monkeypatch, cancel_wait
):
    from contextlib import ExitStack
    from threading import Event
    from types import SimpleNamespace

    from wgsextract_cli.core import file_lock
    from wgsextract_cli.core.download_progress import DownloadCancelled

    fake_somalier_downloads()
    base = tmp_path / "somalier"
    base.mkdir()
    now = 0.0
    cancel = Event()
    with ExitStack() as owner:
        owner.enter_context(file_lock.exclusive_lock(base / ".install"))

        def wait(_seconds):
            nonlocal now
            now += 31
            if cancel_wait:
                cancel.set()
            elif now > 31:
                owner.close()

        monkeypatch.setattr(
            file_lock, "time", SimpleNamespace(monotonic=lambda: now, sleep=wait)
        )
        if cancel_wait:
            with pytest.raises(DownloadCancelled, match="cancelled"):
                somalier_resources.install(str(tmp_path), cancel=cancel)
            assert not (base / "1kg-somalier").exists()
        else:
            installed = somalier_resources.install(str(tmp_path), cancel=cancel)
            assert base / "1kg-somalier" in installed
            _, sketches = somalier_resources.require_ancestry(str(tmp_path))
            assert len(sketches) == 3
