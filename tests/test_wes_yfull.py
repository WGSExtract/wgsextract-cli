"""Exome (WES) regions from the reference library: subsetting, per-target
coverage and telling an exome from low-coverage WGS; and the T2T Y+MT BAM
yFull asks for (``reads extract --region ymt --t2t``)."""

import builtins
import csv
import os
import random
import shutil
import subprocess
import sys
import threading
from argparse import Namespace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import T2T_CONTIGS, needs_tools, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.inspect.sequencing import screen_sequencing
from wgsextract_cli.commands.reads import _yfull as _extract_yfull
from wgsextract_cli.core import process_registry, wes_regions, yfull_realign
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library.mitochondrial import RCRS_MD5
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.core.wes_regions import (
    WesScreen,
    find_wes_bed,
    renamed_regions,
)

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL: Any = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _load_pysam() -> Any:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        with _PYSAM_LOCK:
            if _PYSAM_MOD is _PYSAM_SENTINEL:
                try:
                    import pysam as mod
                except ImportError:  # pragma: no cover - Windows/minimal fallback
                    mod = None
                _PYSAM_MOD = mod
    return _PYSAM_MOD


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, (str, os.PathLike)):
        return False
    raw_cwd = os.fspath(cwd)
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return False
    candidate = Path(raw_cwd)
    try:
        return candidate.is_dir() and candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

HG38_CHR1 = 248_956_422
ON_TARGET = 80
# One exome target, chr1:1001-1200 (BED 1000-1200), and one on chrM.
EXOME_BED = "chr1\t1000\t1200\tEX1\nchr1\t5000\t5100\tEX2\nchrM\t100\t200\tEXM\n"


def _resolve_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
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


def _run_wes_samtools_query(
    cmd: Sequence[Any],
    *,
    pysam_mod: Any,
    samtools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    if pysam_mod is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    if any(not isinstance(item, (str, os.PathLike)) for item in cmd[1:]):
        return None
    if not _matches_tool(exe, samtools_expected, path_env):
        return None
    args = [str(item) for item in cmd[1:]]
    sub = args[0]

    # samtools view -H <bam>
    if sub == "view" and len(args) == 3 and args[1] == "-H":
        target = args[2]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(target, "rb") as af:
                    return (0, str(af.header), "")
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # samtools idxstats <bam>
    if sub == "idxstats" and len(args) == 2:
        target = args[1]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
            or not (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            return None
        with _PYSAM_LOCK:
            try:
                return (0, str(pysam_mod.idxstats(target)), "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    # samtools quickcheck [-v] -u [--] <bam>
    if sub == "quickcheck" and args[-1].lower().endswith(".bam"):
        flags = args[1:-1]
        target = args[-1]
        if (
            flags in (["-u"], ["-u", "--"], ["-v", "-u"], ["-v", "-u", "--"])
            and target
            and not target.startswith("-")
            and Path(target).is_file()
        ):
            pysam_flags = [f for f in flags if f != "--"]
            with _PYSAM_LOCK:
                try:
                    pysam_mod.quickcheck(*pysam_flags, target)
                    return (0, "", "")
                except (pysam_mod.SamtoolsError, OSError, ValueError):
                    return None

    # samtools faidx <fasta>
    if sub == "faidx" and len(args) == 2:
        target = args[1]
        if not target or target.startswith("-") or not Path(target).is_file():
            return None
        with _PYSAM_LOCK:
            try:
                pysam_mod.faidx(target)
                return (0, "", "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    # samtools dict <fasta> -o <out>
    if sub == "dict" and len(args) == 4 and args[2] == "-o":
        target, dest = args[1], args[3]
        if (
            not target
            or target.startswith("-")
            or not dest
            or dest.startswith("-")
            or not Path(target).is_file()
        ):
            return None
        with _PYSAM_LOCK:
            try:
                pysam_mod.dict(target, "-o", dest)
                return (0, "", "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    return None


def _install_fast_wes_queries(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    pysam_mod = _load_pysam()
    if pysam_mod is None:
        return None
    samtools_expected = _resolve_tool("samtools")
    if samtools_expected is None:
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: Any,
        key: str,
        command: Any,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory in (None, subprocess.Popen)
            and isinstance(command, Sequence)
            and not isinstance(command, (str, bytes))
            and command
            and isinstance(command[0], str)
        ):
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            if (
                _same_cwd(kwargs.get("cwd"))
                and stdin in (None, subprocess.DEVNULL)
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
            ):
                handled = _run_wes_samtools_query(
                    command,
                    pysam_mod=pysam_mod,
                    samtools_expected=samtools_expected,
                    path_env=env["PATH"],
                )
                if handled is not None:
                    rc, out_text, err_text = handled
                    text_mode = bool(
                        kwargs.get("text")
                        or kwargs.get("universal_newlines")
                        or kwargs.get("encoding") is not None
                    )
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        out_text,
                        text=text_mode,
                        fallback_stream=sys.stdout,
                    )
                    err_stream, err_data = _deliver_stream(
                        kwargs.get("stderr"),
                        err_text,
                        text=text_mode,
                        fallback_stream=sys.stderr,
                    )
                    return _CompletedProcess(
                        [str(item) for item in command],
                        rc,
                        stdout=out_stream,
                        stderr=err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_wes_yfull_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_wes_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A reference library holding only the GRCh38 exome BED."""
    folder = tmp_path / "lib"
    folder.mkdir()
    (folder / "xgen_plus_spikein.GRCh38.bed").write_text(EXOME_BED, encoding="utf-8")
    # The setting, not a fake lookup: a module first imported during the test
    # would keep the fake (#2825).
    monkeypatch.setitem(settings, "reference_library", str(folder))
    return folder


def test_2825_library_fixture_leaves_no_fake_in_modules_imported_under_it(
    library, tmp_path, monkeypatch
):
    """A product module first imported while a test runs keeps whatever its
    from-imports find, so a fake library lookup outlived the test that made it
    and sent later N-count lookups in that worker to a deleted folder."""
    from wgsextract_cli.core import alignment
    from wgsextract_cli.core.alignment import ncounts as imported

    # Undone after the test, so other tests keep the module they imported.
    monkeypatch.delitem(sys.modules, imported.__name__)
    monkeypatch.delattr(alignment, "ncounts")
    from wgsextract_cli.core.alignment import ncounts

    assert ncounts is not imported
    assert ncounts.resolve_reference_library() == str(library)

    later = tmp_path / "later"
    monkeypatch.setitem(settings, "reference_library", str(later))
    assert ncounts.resolve_reference_library() == str(later)


def _names(bam) -> set[str]:
    pysam_mod = _load_pysam()
    if pysam_mod is not None and str(bam).lower().endswith(".bam"):
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(str(bam), "rb") as af:
                    return {seg.query_name or "*" for seg in af}
            finally:
                pysam_mod.set_verbosity(prev)
    out = run_command(["samtools", "view", str(bam)], capture_output=True).stdout
    return {line.split("\t")[0] for line in out.splitlines()}


def _exome_sample(tmp_path: Path, *, numeric: bool = False) -> str:
    """A GRCh38-sized alignment with 80 reads stacked on target EX1 and two
    off target, on chrN names or, with ``numeric``, 1 and MT."""
    chr1, chrm = ("1", "MT") if numeric else ("chr1", "chrM")
    lines = [f"@SQ\tSN:{chr1}\tLN:{HG38_CHR1}", f"@SQ\tSN:{chrm}\tLN:16569"]
    seq, qual = "A" * 100, "I" * 100
    lines += [
        f"on{i}\t0\t{chr1}\t{1001 + i % 50}\t60\t100M\t*\t0\t0\t{seq}\t{qual}"
        for i in range(ON_TARGET)
    ]
    lines += [
        f"off{i}\t0\t{chr1}\t{start}\t60\t100M\t*\t0\t0\t{seq}\t{qual}"
        for i, start in enumerate((50_001, 900_001))
    ]
    return sam_to_bam(lines, tmp_path / ("num.bam" if numeric else "exome.bam"))


def test_exome_bed_is_renamed_to_the_alignments_contigs(tmp_path):
    bed = tmp_path / "x.bed"
    bed.write_text("track name=x\n" + EXOME_BED + "chr22\t1\t5\n", encoding="utf-8")
    regions = list(renamed_regions(bed, {"1": HG38_CHR1, "MT": 16569}))
    assert regions == [
        ("1", 1000, 1200, "EX1"),
        ("1", 5000, 5100, "EX2"),
        ("MT", 100, 200, "EXM"),
    ]


def test_exome_bed_is_found_per_build_with_an_install_hint(library):
    assert find_wes_bed("hg38").name == "xgen_plus_spikein.GRCh38.bed"
    with pytest.raises(UsageError, match="TruSeq_Exome_TargetedRegions_v1.2.bed"):
        find_wes_bed("hg19")
    with pytest.raises(UsageError, match="GRCh37/hg19 and GRCh38/hg38 alignments"):
        find_wes_bed("t2t")


@pytest.mark.parametrize(
    ("target", "genome", "expected"),
    [(120.0, 2.5, True), (12.0, 3.0, False), (8.0, 0.2, False), (3.5, 3.0, False)],
)
def test_an_exome_is_deep_on_its_targets_and_shallow_elsewhere(
    target, genome, expected
):
    assert WesScreen(target, genome, "x.bed").is_wes is expected


@needs_tools("samtools")
@pytest.mark.parametrize("numeric", [False, True])
def test_bam_subset_wes_keeps_the_reads_in_the_exome(tmp_path, library, numeric):
    sample = _exome_sample(tmp_path, numeric=numeric)
    out = tmp_path / "out"
    run_wgsextract("reads", "subset", "--input", sample, "--outdir", str(out), "--wes")
    stem = Path(sample).stem
    assert _names(out / f"{stem}_WES.bam") == {f"on{i}" for i in range(ON_TARGET)}
    assert Path(f"{out / stem}_WES.bam.bai").is_file()


@needs_tools("samtools")
def test_bam_subset_wes_with_a_fraction_samples_the_exome_reads(tmp_path, library):
    sample = _exome_sample(tmp_path)
    out = tmp_path / "out"
    run_wgsextract(
        "reads",
        "subset",
        "--input",
        sample,
        "--outdir",
        str(out),
        "--wes",
        "--fraction",
        "0.5",
    )
    kept = _names(out / "exome_WES_subset.bam")
    assert kept < {f"on{i}" for i in range(ON_TARGET)} and kept


@needs_tools("samtools")
@pytest.mark.parametrize("fraction", [None, "0.5"], ids=["full", "sampled"])
@pytest.mark.parametrize("indexed", [True, False], ids=["indexed", "unindexed"])
def test_bam_subset_wes_uses_indexed_multiregion_2653(
    tmp_path, library, monkeypatch, fraction, indexed
):
    from wgsextract_cli.commands import _extract_common as extract_mod
    from wgsextract_cli.commands.reads import extract as reads_extract

    seen_views: list[list[str]] = []
    real_run = extract_mod.run_command

    def spy_run(cmd, *args, **kwargs):
        args_list = [str(part) for part in cmd]
        if (
            len(args_list) >= 2
            and args_list[0] == "samtools"
            and args_list[1] == "view"
        ):
            seen_views.append(args_list)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(extract_mod, "run_command", spy_run)
    monkeypatch.setattr(reads_extract, "run_command", spy_run)

    sample = _exome_sample(tmp_path)
    if not indexed:
        Path(f"{sample}.bai").unlink()
    out = tmp_path / "out"
    extra = ["--fraction", fraction] if fraction is not None else []
    run_wgsextract(
        "reads", "subset", "--input", sample, "--outdir", str(out), "--wes", *extra
    )
    bed_views = [cmd for cmd in seen_views if "-L" in cmd]
    assert len(bed_views) == 1
    assert ("-M" in bed_views[0]) is indexed
    expected_name = "exome_WES_subset.bam" if fraction else "exome_WES.bam"
    kept = _names(out / expected_name)
    if fraction is None:
        assert kept == {f"on{i}" for i in range(ON_TARGET)}
    else:
        assert kept < {f"on{i}" for i in range(ON_TARGET)} and kept


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "--fraction or --wes is required"),
        (["--fraction", "0"], "above 0 and at most 1"),
        (["--wes", "--region", "chr1"], "takes no --region or --gene"),
    ],
)
def test_bam_subset_needs_a_fraction_or_the_exome(tmp_path, argv, message):
    with pytest.raises(UsageError, match=message):
        run_wgsextract("reads", "subset", "--input", str(tmp_path), *argv)


@needs_tools("samtools")
def test_wes_coverage_reports_depth_per_exome_target(tmp_path, library):
    sample = _exome_sample(tmp_path)
    result = api.qc.coverage(
        api.QcCoverageParams(input=Path(sample), wes=True, outdir=tmp_path / "o")
    )
    table = tmp_path / "o" / "exome.bam_WES_target_coverage.tsv"
    rows = {
        r["Name"]: r
        for r in csv.DictReader(
            (
                line
                for line in table.read_text(encoding="utf-8").splitlines()
                if not line.startswith("#")
            ),
            delimiter="\t",
        )
    }
    assert set(rows) == {"EX1", "EX2", "EXM"}
    assert float(rows["EX1"]["Mean depth"]) > 10
    assert rows["EX2"]["Low"] in ("1", "true", "True")
    assert result.metrics["targets"] == 3
    assert str(library / "xgen_plus_spikein.GRCh38.bed") in {
        i.path for i in result.inputs
    }


def test_wes_coverage_excludes_by_and_bins(tmp_path):
    with pytest.raises(UsageError, match="--wes can't be combined with --by"):
        api.QcCoverageParams(input=tmp_path, wes=True, by=tmp_path)
    with pytest.raises(UsageError, match="--wes can't be combined with --bins"):
        api.QcCoverageParams(input=tmp_path, wes=True, bins=True)


@needs_tools("samtools")
def test_a_shallow_genome_deep_on_its_exome_is_tagged_wes(tmp_path, library):
    sample = _exome_sample(tmp_path)
    header = run_command(["samtools", "view", "-H", sample], capture_output=True)
    data = {"metrics": {"ard_mapped": 0.01}, "avg_read_len": 100}
    assert screen_sequencing(data, sample, header.stdout, None, str(tmp_path))
    assert data["sequencing_type"] == "WES"
    assert data["metrics"]["ard_wes"] > 10
    # Measured once: a cached tag is kept.
    assert not screen_sequencing(data, sample, header.stdout, None, str(tmp_path))


@needs_tools("samtools")
@pytest.mark.parametrize("reads,genome_depth", [(40, 1.0), (80, 4.0)])
def test_wes_screen_does_not_round_up_to_a_threshold(
    tmp_path, library, reads, genome_depth
):
    lines = [f"@SQ\tSN:chr1\tLN:{HG38_CHR1}", "@SQ\tSN:chrM\tLN:16569"]
    # One base falls outside the 400 target bases: 9.9975x or 19.9975x.
    for i in range(reads):
        start = 1000 if i == 0 else 1001
        lines.append(
            f"r{i}\t0\tchr1\t{start}\t60\t100M\t*\t0\t0\t{'A' * 100}\t{'I' * 100}"
        )
    sample = sam_to_bam(lines, tmp_path / "borderline.bam")
    header = run_command(["samtools", "view", "-H", sample], capture_output=True)
    data = {"metrics": {"ard_mapped": genome_depth}, "avg_read_len": 100}
    assert screen_sequencing(data, sample, header.stdout, None, str(tmp_path))
    assert data["sequencing_type"] == "WGS"
    assert data["metrics"]["ard_wes"] == reads / 4

    # Before the screen version, rounded target depth was classified as WES.
    data.pop("wes_screen_version", None)
    data["sequencing_type"] = "WES"
    assert screen_sequencing(data, sample, header.stdout, None, str(tmp_path))
    assert data["sequencing_type"] == "WGS"
    assert not screen_sequencing(data, sample, header.stdout, None, str(tmp_path))


def test_a_deep_genome_is_wgs_without_measuring(tmp_path, monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("a deep genome isn't screened")

    monkeypatch.setattr(
        "wgsextract_cli.commands.inspect.sequencing.screen_wes", unexpected
    )
    data = {"metrics": {"ard_mapped": 31.0}}
    assert screen_sequencing(data, "x.bam", "", None, str(tmp_path))
    assert data["sequencing_type"] == "WGS"


def test_stale_wes_classification_is_removed_without_an_index(tmp_path):
    data = {
        "sequencing_type": "WES",
        "wes_regions": "old.bed",
        "metrics": {"ard_mapped": 1.0, "ard_wes": 10.0},
    }
    assert screen_sequencing(
        data, str(tmp_path / "unindexed.bam"), "", None, str(tmp_path)
    )
    assert "sequencing_type" not in data
    assert "wes_regions" not in data
    assert "ard_wes" not in data["metrics"]


def test_wes_screen_without_a_library_bed_leaves_the_type_unknown(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(wes_regions, "find_wes_bed", _no_bed)
    assert wes_regions.screen_wes("x.bam", {"chr1": HG38_CHR1}, 1.0, tmp_path) is None


def _no_bed(*_args):
    raise UsageError("no BED")


def test_t2t_reference_is_the_librarys_chm13(tmp_path, monkeypatch):
    lib = tmp_path / "lib"
    monkeypatch.setattr(yfull_realign, "resolve_reference_library", lambda *_: str(lib))
    with pytest.raises(UsageError, match="ref get T2Tv20"):
        _extract_yfull.t2t_reference(None)
    fasta = lib / "genomes" / "chm13v2.0.fa.gz"
    fasta.parent.mkdir(parents=True)
    fasta.write_bytes(b"")
    assert _extract_yfull.t2t_reference(None) == str(fasta)


def test_t2t_takes_no_y_scope(tmp_path):
    with pytest.raises(UsageError, match="--y-scope associated requires"):
        api.ReadsExtractParams(
            region="ymt", input=tmp_path, t2t=True, y_scope="associated"
        )


@needs_tools("samtools")
@pytest.mark.parametrize(
    ("y_length", "mt_tag"), [(57227415, ""), (62460029, f"\tM5:{RCRS_MD5}")]
)
def test_mixed_t2t_input_needs_realignment(tmp_path, monkeypatch, y_length, mt_tag):
    monkeypatch.setattr(
        yfull_realign, "resolve_reference_library", lambda *_: str(tmp_path)
    )
    sample = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:248387328",
            f"@SQ\tSN:chrY\tLN:{y_length}",
            f"@SQ\tSN:chrM\tLN:16569{mt_tag}",
            "y\t0\tchrY\t101\t60\t10M\t*\t0\t0\tAAAAAAAAAA\tIIIIIIIIII",
        ],
        tmp_path / "mixed.bam",
    )
    run_wgsextract("library", "facts", "set", "--input", sample, "--sex", "Male")
    with pytest.raises(UsageError, match="ref get T2Tv20"):
        run_wgsextract("reads", "extract", "--region", "ymt", "-i", sample, "--t2t")


@needs_tools("samtools")
def test_t2t_input_has_its_y_and_mt_extracted_without_realigning(tmp_path):
    # No T2T reference is installed here, so realigning would fail the command.
    header = [f"@SQ\tSN:{n}\tLN:{length}" for n, length in T2T_CONTIGS.items()]
    reads = [
        f"{c}_r\t0\t{c}\t101\t60\t10M\t*\t0\t0\tAAAAAAAAAA\tIIIIIIIIII"
        for c in T2T_CONTIGS
    ]
    sample = sam_to_bam(header + reads, tmp_path / "t2t.bam")
    run_wgsextract("library", "facts", "set", "--input", sample, "--sex", "Male")
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        sample,
        "--outdir",
        str(tmp_path),
        "--t2t",
    )
    assert _names(tmp_path / "t2t_Y_MT_T2T.bam") == {"chrY_r", "chrM_r"}


@needs_tools("bwa", "samtools")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_other_builds_y_and_mt_reads_are_realigned_to_t2t(tmp_path, monkeypatch):
    rng = random.Random(3)
    seqs = {c: "".join(rng.choice("ACGT") for _ in range(3000)) for c in CONTIGS}
    target = write_fasta(tmp_path / "t2t" / "chm13v2.0.fa", seqs)
    monkeypatch.setattr(_extract_yfull, "t2t_reference", lambda _ref: str(target))
    # The source names its contigs differently and has a Y-associated contig.
    lines = ["@HD\tVN:1.6\tSO:unsorted"] + [
        f"@SQ\tSN:{OLD[c]}\tLN:3000" for c in CONTIGS
    ]
    for contig in CONTIGS:
        genome = seqs[contig]
        for i, start in enumerate(range(100, 2500, 200)):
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
    run_wgsextract("library", "facts", "set", "--input", sample, "--sex", "Male")
    out = tmp_path / "out"
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        sample,
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "old_Y_MT_T2T.bam"
    contigs = {
        line.split("\t")[2]
        for line in run_command(
            ["samtools", "view", str(final)], capture_output=True
        ).stdout.splitlines()
    }
    assert contigs == {"chrY", "chrM"}
    assert {n.split("_")[0] for n in _names(final)} == {"chrY", "chrM"}
    assert Path(f"{final}.bai").is_file()
    # Only the final BAM and its index are left.
    assert sorted(p.name for p in out.iterdir() if not p.name.startswith(".")) == [
        "old_Y_MT_T2T.bam",
        "old_Y_MT_T2T.bam.bai",
    ]


CONTIGS = ("chr1", "chrY", "chrM")
OLD = {"chr1": "1", "chrY": "Y", "chrM": "MT"}


def test_an_exome_is_reported_as_wes_not_low_coverage():
    from wgsextract_cli.commands.inspect._reporting import _record_info
    from wgsextract_cli.commands.inspect.render import render_info
    from wgsextract_cli.core.results import CommandResult, collecting

    data = {
        "avg_read_len": 150,
        "gender": "Male",
        "sequencing_type": "WES",
        "metrics": {"ard_mapped": 2.4, "ard_wes": 121.3},
    }
    text = render_info(data, detailed=True)
    assert "WES (exome; 121 x over the exome regions)" in text
    assert "ARD (WES)" in text
    collected = CommandResult(command="info")
    with collecting(collected):
        _record_info(data, "exome.bam")
    codes = [w.code for w in collected.warnings]
    assert "wes_alignment" in codes and "low_coverage" not in codes
    assert collected.metrics["sequencing_type"] == "WES"
    assert collected.metrics["ard_wes"] == 121.3

    shallow = {"avg_read_len": 150, "gender": "Male", "metrics": {"ard_mapped": 2.4}}
    collected = CommandResult(command="info")
    with collecting(collected):
        _record_info(shallow, "lowpass.bam")
    assert [w.code for w in collected.warnings] == ["low_coverage"]


@needs_tools("samtools", "bgzip")
def test_2228_yfull_deps_ready_never_opens_oversized_candidate_fai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tools ready`` checks the 8 MiB .fai bound before opening candidate indexes."""
    from wgsextract_cli.commands._readiness_tools import command_tools
    from wgsextract_cli.core import yfull_realign
    from wgsextract_cli.core.ref_library.assets import reference_dict_path

    lib = tmp_path / "lib"
    genomes = lib / "genomes"
    genomes.mkdir(parents=True)

    seqs = {"chr1": "A" * 500, "chrY": "C" * 500, "chrM": "G" * 500}
    huge_fa = write_fasta(genomes / "a_huge.fa", seqs)
    run_command(["samtools", "faidx", str(huge_fa)])
    huge_fai = Path(f"{huge_fa}.fai")
    os.truncate(huge_fai, (8 << 20) + 1)

    good_fa = write_fasta(genomes / "hs38.fa", seqs)
    run_command(["samtools", "faidx", str(good_fa)])
    run_command(["samtools", "dict", str(good_fa), "-o", reference_dict_path(good_fa)])

    cram_dir = tmp_path / "work"
    cram_dir.mkdir()
    pb_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:500",
            "@SQ\tSN:chrY\tLN:500",
            "@SQ\tSN:chrM\tLN:500",
            "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
            f"m64001_1/1/ccs\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'C' * 50}\t{'I' * 50}\tRG:Z:pb1",
            f"m64001_1/1/ccs\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'C' * 50}\t{'I' * 50}\tRG:Z:pb1",
        ],
        tmp_path / "pb_pe.bam",
    )
    cram = cram_dir / "pb_pe.cram"
    run_command(["samtools", "view", "-C", "-T", str(good_fa), "-o", str(cram), pb_bam])
    run_command(["samtools", "index", str(cram)])

    target = os.path.normcase(os.path.abspath(huge_fai))
    real_path_open = Path.open
    real_builtin_open = builtins.open

    def _guard(candidate: Any) -> None:
        if (
            isinstance(candidate, (str, os.PathLike))
            and os.path.normcase(os.path.abspath(candidate)) == target
        ):
            raise AssertionError(f"oversized index was opened: {candidate}")

    def guarded_path_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        _guard(self)
        return real_path_open(self, *args, **kwargs)

    def guarded_builtin_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        _guard(file)
        return real_builtin_open(file, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", guarded_path_open)
        scoped.setattr(builtins, "open", guarded_builtin_open)
        # Oversized earlier .fai is never opened and blocks skipping to hs38.fa,
        # so the PacBio CRAM is not decoded (remains minimap2).
        assert yfull_realign.yfull_realign_mappers(cram, ref=lib) == ("minimap2",)
        tools = command_tools(
            Namespace(
                _command="reads extract", region="ymt", input=cram, ref=lib, t2t=True
            )
        )
        assert "minimap2" in tools and "bwa" not in tools

    # Removing the oversized candidate lets tools ready resolve hs38.fa and decode paired reads -> bwa.
    for path in genomes.glob("a_huge.*"):
        path.unlink()
    assert yfull_realign.yfull_realign_mappers(cram, ref=lib) == ("bwa",)
