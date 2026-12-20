import hashlib
import json
import os
import random
import shutil
import subprocess
import tempfile
import threading
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from scripts.build_microarray_chm13_map import write_site_map
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.microarray_helpers import microarray_params
from tests.prepared_data import cacheable_tool
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.microarray import chm13_indels
from wgsextract_cli.core.microarray.chm13 import CHM13Catalogue, ReferenceContig
from wgsextract_cli.core.microarray.chm13_indels import (
    FlankedSite,
    call_chm13_indels,
    expected_ploidy,
    flank_evidence,
    flanked_sites,
    likelihood_gq,
    native_probe_sites,
    read_haplotype,
    supported_call,
)
from wgsextract_cli.core.microarray.indel_probes import IndelProbe, IndelSite
from wgsextract_cli.core.microarray.site_map import SiteProjection, load_site_map

_pysam: Any
try:
    import pysam as _pysam
    import pysam.bcftools as _pysam_bcftools
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None
    _pysam_bcftools = None

_PYSAM_LOCK = threading.Lock()
_REAL_CHM13_RUN_PIPELINE = chm13_indels.run_pipeline


def _resolved_cacheable_tool(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str | None) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _install_safe_terminate_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    """Filter synthetic in-process handles (pid <= 0) before OS signal calls."""
    if getattr(process_registry.terminate_trees, "_filters_nonpositive_pid", False):
        return
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        live = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if live:
            real_terminate(live)

    _safe_terminate._filters_nonpositive_pid = True  # type: ignore[attr-defined]
    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)


def _run_pysam_indel_tool(
    cmd: list[str],
    *,
    tools: dict[str, Path | None],
    path_env: str | None,
) -> tuple[int, str, str] | None:
    if _pysam is None or _pysam_bcftools is None or len(cmd) < 2:
        return None
    exe = cmd[0]
    stem = Path(exe).stem.lower()
    if stem not in tools or not _matches_tool(exe, tools[stem], path_env):
        return None
    args = cmd[1:]

    if stem == "samtools":
        if len(args) == 4 and args[0] == "faidx" and args[1] == "-r":
            regions_path, fasta = Path(args[2]), Path(args[3])
            if not regions_path.is_file() or not fasta.is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    regions = [
                        line.strip()
                        for line in regions_path.read_text(
                            encoding="utf-8"
                        ).splitlines()
                        if line.strip()
                    ]
                    with _pysam.FastaFile(str(fasta)) as fa:
                        out = "".join(
                            f">{region}\n{fa.fetch(region=region)}\n"
                            for region in regions
                        )
                    return (0, out, "")
                except (OSError, ValueError, KeyError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) >= 3 and args[0] == "view" and args[-1] != "-":
            target = Path(args[-1])
            if not target.is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    out = _pysam.view(*args[1:])
                    return (0, str(out), "")
                except (OSError, ValueError, _pysam.SamtoolsError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if stem == "bgzip":
        if len(args) == 2 and args[0] == "-f" and Path(args[1]).is_file():
            src = Path(args[1])
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_compress(str(src), f"{src}.gz", force=True)
                    src.unlink()
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if stem == "tabix":
        if len(args) == 7 and args[:6] == ["-s", "1", "-b", "2", "-e", "2"]:
            target = Path(args[6])
            if not target.is_file() or Path(f"{target}.tbi").exists():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(
                        str(target), seq_col=0, start_col=1, end_col=1, force=False
                    )
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if stem == "bcftools":
        if (
            len(args) == 5
            and args[0] == "query"
            and args[1] == "-u"
            and args[2] == "-f"
        ):
            target = Path(args[4])
            if not target.is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    out = _pysam_bcftools.query(*args[1:])
                    return (0, str(out), "")
                except (OSError, ValueError, _pysam.SamtoolsError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if (
            len(args) == 7
            and args[0] == "norm"
            and args[1] == "-f"
            and args[3] == "-Ov"
            and args[4] == "-o"
        ):
            fasta, out_path, in_path = Path(args[2]), Path(args[5]), Path(args[6])
            if not fasta.is_file() or not in_path.is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam_bcftools.norm(
                        "-f",
                        str(fasta),
                        "-Ov",
                        "-o",
                        str(out_path),
                        str(in_path),
                        catch_stdout=False,
                    )
                    return (0, "", "")
                except (OSError, ValueError, _pysam.SamtoolsError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
    return None


def _hash_file_with_sidecars(hasher: Any, path: Path) -> None:
    hasher.update(path.read_bytes())
    for ext in (".bai", ".csi", ".crai", ".fai", ".gzi", ".tbi"):
        sidecar = Path(f"{path}{ext}")
        if sidecar.is_file():
            hasher.update(ext.encode())
            hasher.update(sidecar.read_bytes())


def _run_pysam_chm13_pipeline(
    stages: Sequence[Sequence[object]],
    cache_dir: Path,
    bcftools_expected: Path | None,
) -> bool:
    """Execute the 3-stage bcftools mpileup|call|norm pipeline via pysam + content cache."""
    if _pysam is None or _pysam_bcftools is None or bcftools_expected is None:
        return False
    if len(stages) != 3:
        return False
    cmd_stages = [[str(part) for part in stage] for stage in stages]
    if not all(
        len(s) >= 2 and _matches_tool(s[0], bcftools_expected, None) for s in cmd_stages
    ):
        return False
    mpileup, call, norm = cmd_stages
    if (
        mpileup[1] != "mpileup"
        or call[1] != "call"
        or norm[1] != "norm"
        or "-o" not in norm
    ):
        return False
    # Reject unexpected output-path or output-type overrides on upstream stages
    # so only the expected uncompressed-BCF pipe shape is accelerated.
    for upstream in (mpileup[2:], call[2:]):
        if "-Ou" not in upstream:
            return False
        for tok in upstream:
            if (
                tok in ("-o", "--output", "-O", "--output-type")
                or tok.startswith(("-o", "--output=", "--output-type="))
                or (tok.startswith("-O") and tok != "-Ou")
            ):
                return False
    out_idx = norm.index("-o")
    if out_idx + 1 >= len(norm):
        return False
    out_vcf = Path(norm[out_idx + 1])

    # Build content hash including all input files and their sidecar indexes.
    stage_file_flags = (
        {"-f", "-T", "-R"},
        {"-T", "--ploidy-file", "--samples-file"},
        {"-f"},
    )
    hasher = hashlib.sha256()
    hasher.update(str(bcftools_expected).encode())
    stat = bcftools_expected.stat()
    hasher.update(f"{stat.st_size}:{stat.st_mtime_ns}".encode())
    for stage_idx, stage in enumerate(cmd_stages):
        file_flags = stage_file_flags[stage_idx]
        hasher.update(f"stage:{stage_idx}".encode())
        i = 1
        while i < len(stage):
            tok = stage[i]
            if stage_idx == 2 and tok == "-o" and i + 1 < len(stage):
                hasher.update(b"-o:<OUT>")
                i += 2
                continue
            if tok in file_flags and i + 1 < len(stage):
                file_path = Path(stage[i + 1])
                if not file_path.is_file():
                    return False
                hasher.update(tok.encode())
                _hash_file_with_sidecars(hasher, file_path)
                i += 2
                continue
            if stage_idx == 0 and i == len(stage) - 1:
                bam_path = Path(tok)
                if not bam_path.is_file():
                    return False
                hasher.update(b"<INPUT>")
                _hash_file_with_sidecars(hasher, bam_path)
                i += 1
                continue
            hasher.update(tok.encode())
            i += 1

    cached = cache_dir / f"{hasher.hexdigest()}.vcf.gz"
    if cached.is_file():
        shutil.copy2(cached, out_vcf)
        return True

    # Strip --threads from mpileup (single-threaded in-process avoids pool setup)
    mp_args = []
    i = 2
    while i < len(mpileup):
        if mpileup[i] == "--threads" and i + 1 < len(mpileup):
            i += 2
            continue
        mp_args.append(mpileup[i])
        i += 1
    bam_arg = mp_args.pop()
    call_args = call[2:]
    norm_args = norm[2:]

    with tempfile.TemporaryDirectory(prefix="wgse-chm13-pysam-") as tmp_dir:
        tmp = Path(tmp_dir)
        mp_bcf = tmp / "mpileup.bcf"
        call_bcf = tmp / "call.bcf"
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                _pysam_bcftools.mpileup(
                    *mp_args, "-o", str(mp_bcf), bam_arg, catch_stdout=False
                )
                _pysam_bcftools.call(
                    *call_args, "-o", str(call_bcf), str(mp_bcf), catch_stdout=False
                )
                _pysam_bcftools.norm(*norm_args, str(call_bcf), catch_stdout=False)
            except (OSError, ValueError, _pysam.SamtoolsError):
                return False
            finally:
                _pysam.set_verbosity(prev)
    if not out_vcf.is_file():
        return False
    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / f"{cached.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    shutil.copy2(out_vcf, staging)
    os.replace(staging, cached)
    return True


@pytest.fixture(scope="module")
def _chm13_pipeline_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "chm13-indel-pipeline")


@pytest.fixture(scope="module")
def _chm13_chrom_fixtures(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, dict[str, Any]]:
    """Build immutable per-chromosome FASTA/manifest/mapping once per module."""
    root_base = tmp_path_factory.mktemp("chm13-chroms")
    built: dict[str, dict[str, Any]] = {}
    for suffix in ("1", "X", "Y", "MT"):
        chrom = "chrM" if suffix == "MT" else "chr" + suffix
        cdir = root_base / chrom
        cdir.mkdir()
        rng = random.Random(220)
        sequence = "".join(rng.choices("ACGT", k=2000))
        sequence = sequence[:799] + "CGTA" + sequence[803:]
        fasta = write_fasta(cdir / "native.fa", {chrom: sequence})
        templates = cdir / "templates"
        (templates / "raw_file_templates/body").mkdir(parents=True)
        (templates / "raw_file_templates/body/23andMe_V4.txt").write_text(
            f"rsProbe\t{suffix}\t700\nrsAlias\t{suffix}\t700\n", encoding="utf-8"
        )
        context = sequence[740:800] + "[GT/-]" + sequence[802:862]
        manifest = cdir / "manifest.csv"
        manifest.write_text(
            "Name,SNP,GenomeBuild,Chr,MapInfo,SourceSeq\n"
            f"rsProbe,[I/D],37,{suffix},700,{context}\n",
            encoding="utf-8",
        )
        mapping = load_site_map(
            write_site_map(
                [SiteProjection(chrom, 700, chrom, 800, False, "mapped", "ref_equal")],
                {chrom: 2000},
                {chrom: 2000},
                cdir / "map",
                {},
            )
        )
        contigs = {
            chrom: ReferenceContig(2000, hashlib.md5(sequence.encode()).hexdigest())
        }
        built[suffix] = {
            "chrom": chrom,
            "sequence": sequence,
            "fasta": fasta,
            "templates": templates,
            "manifest": manifest,
            "mapping": mapping,
            "contigs": contigs,
        }
    return built


@pytest.fixture(autouse=True)
def _fast_chm13_htslib(
    monkeypatch: pytest.MonkeyPatch, _chm13_pipeline_cache: Path
) -> None:
    if _pysam is None:
        return
    _install_safe_terminate_trees(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    tools = {
        name: _resolved_cacheable_tool(name)
        for name in ("samtools", "bcftools", "bgzip", "tabix")
    }
    if not any(tools.values()):
        return

    if not getattr(
        process_registry.ProcessRegistry.spawn, "_chm13_pysam_wrapped", False
    ):
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            name: str,
            cmd: Sequence[str],
            *,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            cmd_list = [str(part) for part in cmd]
            cwd = kwargs.get("cwd")
            stdin = kwargs.get("stdin")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            if same_cwd and stdin in (None, subprocess.DEVNULL):
                env = kwargs.get("env")
                path_env = env.get("PATH") if isinstance(env, Mapping) else None
                result = _run_pysam_indel_tool(cmd_list, tools=tools, path_env=path_env)
                if result is not None:
                    code, stdout_text, stderr_text = result
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    stdout_target = kwargs.get("stdout")
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stdout_text += stderr_text
                        stderr_text = ""
                        stderr_target = None
                    out_stream, out_data = _deliver_stream(
                        stdout_target, stdout_text, text=text, fallback_stream=None
                    )
                    err_stream, err_data = _deliver_stream(
                        stderr_target, stderr_text, text=text, fallback_stream=None
                    )
                    return _CompletedProcess(
                        cmd_list,
                        code,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)

        _spawn._chm13_pysam_wrapped = True  # type: ignore[attr-defined]
        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)

    if not getattr(chm13_indels.run_pipeline, "_chm13_pysam_wrapped", False):
        real_run_pipeline = chm13_indels.run_pipeline
        bcftools_expected = tools["bcftools"]

        def _fast_run_pipeline(stages: Sequence[Any], **kwargs: Any) -> None:
            if (
                kwargs.get("stdin") is None
                and kwargs.get("stdout") is None
                and kwargs.get("env") is None
                and kwargs.get("cancel_event") is None
                and _run_pysam_chm13_pipeline(
                    stages, _chm13_pipeline_cache, bcftools_expected
                )
            ):
                return
            real_run_pipeline(stages, **kwargs)

        _fast_run_pipeline._chm13_pysam_wrapped = True  # type: ignore[attr-defined]
        monkeypatch.setattr(chm13_indels, "run_pipeline", _fast_run_pipeline)


LEFT = "ACCGTGACTGCATGC"
RIGHT = "GACTACGTAGCTGCA"
SITE = FlankedSite(IndelSite("chr1", 100, "CGT", "C", "I"), LEFT, RIGHT)


def _read(name, cigar, sequence, *, start=85, flag=0, mapq=60):
    return [
        name,
        str(flag),
        "chr1",
        str(start),
        str(mapq),
        cigar,
        "*",
        "0",
        "0",
        sequence,
        "I" * len(sequence),
    ]


def test_complete_flanks_and_repeat_equivalent_deletions_not_anchor_bases():
    ref = LEFT + "CGT" + RIGHT
    alt = LEFT + "C" + RIGHT
    assert read_haplotype(_read("R", "33M", ref), SITE) == "ref"
    assert read_haplotype(_read("A", "16M2D15M", alt), SITE) == "alt"
    assert read_haplotype(_read("partial", "20M", ref[:20]), SITE) is None
    assert read_haplotype(_read("wrong", "33M", "T" + ref[1:]), SITE) is None
    assert read_haplotype(_read("other", "16M1D16M", LEFT + "CT" + RIGHT), SITE) == "!"
    assert (
        read_haplotype(_read("spanning", "10M30D15M", LEFT[:10] + RIGHT), SITE) == "!"
    )
    assert read_haplotype(_read("skip", "16M2N15M", alt), SITE) == "!"
    low = _read("low", "33M", ref)
    low[10] = "!" + low[10][1:]
    assert read_haplotype(low, SITE) is None


def test_fragment_deduplication_conflicts_and_read_quality_are_fail_closed():
    ref, alt = LEFT + "CGT" + RIGHT, LEFT + "C" + RIGHT
    rows = [
        _read("pair", "33M", ref),
        _read("pair", "33M", ref),
        _read("alternate", "16M2D15M", alt),
        _read("secondary", "16M2D15M", alt, flag=256),
        _read("duplicate", "16M2D15M", alt, flag=1024),
        _read("supplementary", "16M2D15M", alt, flag=2048),
        _read("lowmapq", "16M2D15M", alt, mapq=19),
    ]
    evidence = flank_evidence(("\t".join(row) for row in rows), {"P": SITE})
    assert evidence["P"] == Counter(ref=1, alt=1)
    rows.append(_read("pair", "16M2D15M", alt))
    assert (
        flank_evidence(("\t".join(row) for row in rows), {"P": SITE})["P"]["ambiguous"]
        == 1
    )


@pytest.mark.parametrize(
    ("cigar", "sequence"),
    [
        ("14M4D15M", LEFT[:14] + RIGHT),
        ("16M4D13M", LEFT + "C" + RIGHT[2:]),
    ],
)
def test_contained_core_overlapping_deletions_quarantine_reference_calls(
    cigar, sequence
):
    deletion = _read("contained", cigar, sequence)
    assert read_haplotype(deletion, SITE) == "!"
    rows = [_read(f"ref{i}", "33M", LEFT + "CGT" + RIGHT) for i in range(4)]
    rows.append(deletion)
    evidence = flank_evidence(("\t".join(row) for row in rows), {"P": SITE})["P"]
    assert supported_call("II", SITE.site, evidence, 2) == "--"


def test_contained_repeat_equivalent_deletion_requires_complete_haplotype():
    probe = FlankedSite(IndelSite("chr1", 100, "CAA", "C", "I"), LEFT, "A" + "T" * 14)
    assert (
        read_haplotype(_read("equivalent", "17M2D14M", LEFT + "CA" + "T" * 14), probe)
        == "alt"
    )


@needs_tools("samtools")
@pytest.mark.parametrize("insertion", [False, True])
@pytest.mark.parametrize("motif", ["A", "AT"])
def test_long_repeat_requires_spanning_unique_outer_flanks(tmp_path, insertion, motif):
    repeat = motif * 30
    sequence = "T" * 84 + LEFT + "G" + repeat + RIGHT + "T" * 100
    fasta = write_fasta(tmp_path / "repeat.fa", {"chr1": sequence})
    site = (
        IndelSite("chr1", 100, "G", "G" + motif, "D")
        if insertion
        else IndelSite("chr1", 100, "G" + motif, "G", "I")
    )
    probe = flanked_sites({"P": site}, str(fasta), tmp_path)["P"]
    assert probe.start == 85 and probe.end == 115 + len(repeat)
    partial = _read("partial", "46M", sequence[79:125], start=80)
    assert read_haplotype(partial, probe) is None
    alt = LEFT + "G" + motif * (31 if insertion else 29) + RIGHT
    size = len(motif)
    left_cigar = (
        f"16M{size}I{len(repeat) + 15}M"
        if insertion
        else f"16M{size}D{len(repeat) - size + 15}M"
    )
    right_cigar = (
        f"{16 + len(repeat)}M{size}I15M"
        if insertion
        else f"{16 + len(repeat) - size}M{size}D15M"
    )
    assert read_haplotype(_read("left", left_cigar, alt), probe) == "alt"
    assert read_haplotype(_read("right", right_cigar, alt), probe) == "alt"
    assert (
        read_haplotype(
            _read(
                "repeat-overlap",
                f"40M{len(repeat) - 20}D11M",
                LEFT + "G" + repeat[:24] + RIGHT[4:],
            ),
            probe,
        )
        == "!"
    )
    rows = [
        _read(f"partial{i}", "46M", sequence[79:125], start=80) for i in range(3)
    ] + [_read(f"alt{i}", right_cigar, alt) for i in range(3)]
    evidence = flank_evidence(("\t".join(row) for row in rows), {"P": probe})["P"]
    assert evidence == Counter(alt=3)
    assert supported_call("DI", site, evidence, 2) == "--"
    assert supported_call("II" if insertion else "DD", site, evidence, 2) != "--"
    rows += [
        _read(f"ref{i}", f"{31 + len(repeat)}M", LEFT + "G" + repeat + RIGHT)
        for i in range(3)
    ]
    evidence = flank_evidence(("\t".join(row) for row in rows), {"P": probe})["P"]
    assert supported_call("DI", site, evidence, 2) == "DI"


@needs_tools("samtools")
@pytest.mark.parametrize("insertion", [False, True])
@pytest.mark.parametrize("unbounded", [False, True])
def test_unresolved_repeat_or_nonunique_outer_anchor_no_calls(
    tmp_path, insertion, unbounded
):
    sequence = (
        "T" * 84
        + LEFT
        + "G"
        + "A" * (5000 if unbounded else 30)
        + RIGHT
        + "T" * 20
        + RIGHT
    )
    fasta = write_fasta(tmp_path / "uncertain.fa", {"chr1": sequence})
    site = (
        IndelSite("chr1", 100, "G", "GA", "D")
        if insertion
        else IndelSite("chr1", 100, "GA", "G", "I")
    )
    assert flanked_sites({"P": site}, str(fasta), tmp_path) == {}


@pytest.mark.parametrize(
    ("gt", "pl", "expected"),
    [
        ("0/0", "0,60,214", "60"),
        ("0/1", "70,0,80", "70"),
        ("1", "50,0", "50"),
        ("1/1", "0,10,20", "0"),
        ("0/0", ".", "."),
        ("0/0", "0,40", "."),
        ("0/2", "0,10,20", "."),
    ],
)
def test_forced_hom_ref_gq_requires_complete_biallelic_likelihoods(gt, pl, expected):
    assert likelihood_gq(gt, pl) == expected


@pytest.mark.parametrize(
    ("gt", "evidence", "ploidy", "expected"),
    [
        ("II", Counter(ref=4), 2, "II"),
        ("DI", Counter(ref=2, alt=2), 2, "DI"),
        ("DD", Counter(alt=4), 2, "DD"),
        ("D", Counter(alt=4), 1, "D"),
        ("DD", Counter(alt=4), 1, "--"),
        ("D", Counter(alt=4), 0, "--"),
        ("DI", Counter(ref=5, alt=1), 2, "--"),
        ("II", Counter(ref=4, alt=1), 2, "--"),
        ("II", Counter(ref=4, ambiguous=1), 2, "--"),
        ("--", Counter(ref=40), 2, "--"),
        ("II", Counter(), 2, "--"),
    ],
)
def test_evidence_and_ploidy_cannot_restore_rejected_or_absent_calls(
    gt, evidence, ploidy, expected
):
    assert supported_call(gt, SITE.site, evidence, ploidy) == expected


def test_par_boundaries_masked_y_and_mt_are_not_diploid_or_reference_filled(tmp_path):
    ploidy = tmp_path / "ploidy"
    ploidy.write_text(
        "chrX\t1\t80\tM\t2\nchrX\t81\t1000\tM\t1\n"
        "chrX\t1\t1000\tF\t2\nchrY\t1\t80\tM\t0\n"
        "chrY\t81\t1000\tM\t1\nchrY\t1\t1000\tF\t0\n"
        "chrM\t1\t1000\tM\t1\nchrM\t1\t1000\tF\t1\n",
        encoding="utf-8",
    )
    for chrom, sex, expected in (
        ("chrX", "M", 1),
        ("chrX", "F", 2),
        ("chrY", "F", 0),
        ("chrY", "M", 1),
        ("chrM", "M", 1),
        ("chrM", "F", 1),
    ):
        probe = FlankedSite(IndelSite(chrom, 100, "CGT", "C", "I"), LEFT, RIGHT)
        assert expected_ploidy(ploidy, sex, probe) == expected
    boundary = FlankedSite(IndelSite("chrX", 85, "CGT", "C", "I"), LEFT, RIGHT)
    assert expected_ploidy(ploidy, "M", boundary) == 0


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("kind", "policy", "expected"),
    [
        ("ref", {}, "II"),
        ("het", {}, "DI"),
        ("alt", {}, "DD"),
        ("het", {"min_dp": 100}, "--"),
        ("partial", {}, "--"),
        ("overlap", {}, "--"),
        ("none", {}, "--"),
        ("haploid_X", {}, "D"),
        ("haploid_Y", {}, "D"),
        ("haploid_MT", {}, "D"),
        ("female_Y", {}, "--"),
        # #2609: unmasked chrY takes part of each PAR read; homozygous on chrX
        # alone is not a call.
        ("unmaskedPAR_X", {}, "--"),
    ],
)
def test_real_alignment_native_mapping_normalization_and_vendor_only_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _chm13_chrom_fixtures: dict[str, dict[str, Any]],
    kind: str,
    policy: dict,
    expected: str,
):
    if kind == "het" and not policy:
        # Exercise the unmodified production 3-stage bcftools subprocess pipeline
        # (including --threads and real pipe wiring) on the representative het case.
        monkeypatch.setattr(chm13_indels, "run_pipeline", _REAL_CHM13_RUN_PIPELINE)
    suffix = kind.split("_")[-1] if "_" in kind else "1"
    fixture = _chm13_chrom_fixtures[suffix]
    chrom = fixture["chrom"]
    sequence = fixture["sequence"]
    fasta = fixture["fasta"]
    root = fixture["templates"]
    manifest = fixture["manifest"]
    mapping = fixture["mapping"]
    contigs = fixture["contigs"]
    names: dict[str, str] = {chrom: chrom}
    if kind.startswith("unmaskedPAR"):
        # #2609's names, imported here so the other cases run where they're absent.
        from wgsextract_cli.core.microarray.chm13 import CHM13Names, PARInterval

        catalogue = CHM13Catalogue(
            mapping,
            contigs,
            {chrom: 2000},
            (PARInterval(chrom, 0, 1000),),
            "",
            "",
            "",
            chrY_variants={"y" * 32: "unmasked"},
        )
        names = CHM13Names(names)
        names.chrY_md5 = "y" * 32
    else:
        catalogue = CHM13Catalogue(mapping, contigs, {chrom: 2000}, (), "", "", "")
    rows = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:{chrom}\tLN:2000",
        "@RG\tID:R\tSM:public-test",
    ]
    for i in range(20):
        alt = (
            kind in ("alt", "unmaskedPAR_X")
            or kind.startswith("haploid_")
            or kind == "het"
            and i % 2 == 0
        )
        cigar = "60M2D60M" if alt else "122M"
        bases = sequence[740:800] + sequence[802:862] if alt else sequence[740:862]
        if kind == "partial":
            cigar, bases = "61M", sequence[740:801]
        if kind == "overlap" and i == 0:
            cigar, bases = "40M40D42M", sequence[740:780] + sequence[820:862]
        if kind == "none":
            continue
        read = _read(f"read{i}", cigar, bases, start=741)
        read[2] = chrom
        rows.append("\t".join(read) + "\tRG:Z:R")
    bam = sam_to_bam(rows, tmp_path / "sample.bam")
    ploidy = tmp_path / "ploidy"
    male = 1 if kind.startswith("haploid_") else 2
    female = 0 if suffix == "Y" else 1 if suffix == "MT" else 2
    ploidy.write_text(
        f"{chrom}\t1\t2000\tM\t{male}\n{chrom}\t1\t2000\tF\t{female}\n",
        encoding="utf-8",
    )
    sample_sex = tmp_path / "sex"
    sample_sex.write_text("public-test\tM\n", encoding="utf-8")
    sex_args = (
        ["--samples-file", str(sample_sex)] if kind.startswith("haploid_") else []
    )
    out = tmp_path / "indels"
    result = call_chm13_indels(
        {"23andMe_V4": str(manifest)},
        [str(root)],
        params=microarray_params(input=bam, **policy),
        catalogue=catalogue,
        names=names,
        fasta=str(fasta),
        directory=out,
        regions=[],
        ploidy_path=ploidy,
        sex_args=sex_args,
        threads="1",
    )
    assert result == {"23andMe_V4": {("rsProbe", suffix, "700"): expected}}
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["counts"]["verified_normalized_callable_probes"] == (
        0 if kind in ("female_Y", "unmaskedPAR_X") else 1
    )
    assert summary["reference_filling"] is False


@needs_tools("bcftools", "samtools")
@pytest.mark.parametrize("inverted", [False, True])
def test_native_probe_identity_full_reference_flanks_and_static_overlap_quarantine(
    tmp_path, inverted
):
    rng = random.Random(220)
    sequence = "".join(rng.choices("ACGT", k=2000))
    sequence = sequence[:799] + "CGTA" + sequence[803:]
    fasta = write_fasta(tmp_path / "native.fa", {"chr1": sequence})
    mapping = load_site_map(
        write_site_map(
            [
                SiteProjection(
                    "chr1", pos, "chr1", pos + 100, inverted, "mapped", "ref_equal"
                )
                for pos in range(700, 703)
            ],
            {"chr1": 2000},
            {"chr1": 2000},
            tmp_path / "map",
            {},
        )
    )
    catalogue = CHM13Catalogue(
        mapping,
        {"chr1": ReferenceContig(2000, hashlib.md5(sequence.encode()).hexdigest())},
        {"chr1": 2000},
        (),
        "",
        "",
        "",
    )

    def probe(marker, pos, anchor, size):
        context = (
            sequence[anchor - 60 : anchor]
            + "["
            + sequence[anchor : anchor + size]
            + "/-]"
            + sequence[anchor + size : anchor + size + 60]
        )
        if inverted:
            context = context.translate(str.maketrans("ACGT[]", "TGCA]["))[::-1]
        return IndelProbe(marker, "1", pos, context)

    first = probe("first", 700, 800, 2)
    good = tmp_path / "good"
    good.mkdir()
    assert native_probe_sites(
        {"P0": first}, catalogue, {"chr1": "chr1"}, str(fasta), good
    ) == {
        "P0": IndelSite("chr1", 800, "CGT", "C", "I"),
    }
    bad = tmp_path / "bad"
    bad.mkdir()
    # P0/P1 share an anchor and are removed by normalization; P2 must remain
    # quarantined because its deletion overlaps those original definitions.
    assert (
        native_probe_sites(
            {
                "P0": first,
                "P1": probe("second", 701, 800, 3),
                "P2": probe("third", 702, 801, 1),
            },
            catalogue,
            {"chr1": "chr1"},
            str(fasta),
            bad,
        )
        == {}
    )
