"""Wrong-reference regressions run against real FASTA/BAM/CRAM fixtures."""

import gzip
import os
import random
import shutil
import subprocess
import threading
from argparse import Namespace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_tools,
    sam_to_bam,
    vcf_calls,
    write_fasta,
)
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.calling_reference import validate_calling_reference
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = [
    needs_tools("samtools", "bcftools", "tabix"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]

_THIS_FILE = Path(__file__).resolve()
_SAMTOOLS_LOCK = threading.Lock()
_SnpSampleTemplate = tuple[Path, tuple[tuple[str, str, str, str, str], ...]]
_SNP_SAMPLE_FILES = ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai")


def _resolve_cacheable(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved(
    exe: str, expected: Path | None, *, path_env: str | None = None
) -> bool:
    if expected is None:
        return False
    try:
        has_sep = (
            os.sep in exe or "/" in exe or (os.altsep is not None and os.altsep in exe)
        )
        candidate = exe if has_sep else shutil.which(exe, path=path_env)
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _run_pysam_samtools_query(
    cmd: list[str], expected_samtools: Path | None, *, path_env: str | None = None
) -> tuple[int, str, str] | None:
    if (
        _pysam is None
        or len(cmd) < 3
        or not _matches_resolved(cmd[0], expected_samtools, path_env=path_env)
    ):
        return None
    args = cmd[1:]
    if args[0] == "view" and args[1] == "-H":
        ref: str | None = None
        if len(args) == 3:
            target = args[2]
        elif len(args) == 5 and args[2] == "-T":
            ref, target = args[3], args[4]
        else:
            return None
        if target == "-" or not Path(target).is_file():
            return None
        mode = "rc" if target.lower().endswith(".cram") else "rb"
        with _SAMTOOLS_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                kwargs: dict[str, Any] = {"check_sq": False}
                if ref is not None and mode == "rc":
                    kwargs["reference_filename"] = ref
                with _pysam.AlignmentFile(target, mode, **kwargs) as af:
                    return (0, str(af.header), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    if args[0] == "idxstats" and (
        len(args) == 2 or (len(args) == 4 and args[1] == "-@")
    ):
        target = args[-1]
        if (
            target == "-"
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
            or not (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            return None
        with _SAMTOOLS_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.AlignmentFile(target, "rb") as af:
                    lines = [
                        f"{s.contig}\t{af.get_reference_length(s.contig)}\t{s.mapped}\t{s.unmapped}\n"
                        for s in af.get_index_statistics()
                    ]
                    lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                return (0, "".join(lines), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_calling_ref_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accelerate read-only htslib metadata queries while keeping real calling."""
    if _pysam is None:
        return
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

    expected_samtools = _resolve_cacheable("samtools")
    expected_bcftools = _resolve_cacheable("bcftools")
    expected_tabix = _resolve_cacheable("tabix")
    prev_spawn = process_registry.ProcessRegistry.spawn
    if expected_bcftools is not None or expected_tabix is not None:
        install_fast_htslib_queries(monkeypatch)
        htslib_spawn = process_registry.ProcessRegistry.spawn
    else:
        htslib_spawn = prev_spawn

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
        env = kwargs.get("env")
        if env is not None and not os.path.isabs(cmd_list[0]):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        path_env = env.get("PATH") if isinstance(env, Mapping) else None
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if same_cwd and stdin in (None, subprocess.DEVNULL):
            result = _run_pysam_samtools_query(
                cmd_list, expected_samtools, path_env=path_env
            )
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
        if htslib_spawn is not prev_spawn and (
            _matches_resolved(cmd_list[0], expected_bcftools, path_env=path_env)
            or _matches_resolved(cmd_list[0], expected_tabix, path_env=path_env)
        ):
            if len(cmd_list) == 5 and cmd_list[1:4] == ["view", "-h", "--no-version"]:
                cmd = [cmd_list[0], "view", "--no-version", "-h", cmd_list[4]]
            return htslib_spawn(self, name, cmd, factory=factory, **kwargs)
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _safe_spawn)


@pytest.fixture(scope="module")
def _snp_sample_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _SnpSampleTemplate:
    """Session-cached default ``snp_sample`` copied per test via ``shutil.copy2``."""
    samtools = get_tool_path("samtools")
    assert samtools is not None

    def _build(staging: Path) -> None:
        rng = random.Random(7)
        ref = "".join(rng.choice("ACGT") for _ in range(3000))
        sample_bases = list(ref)
        calls: list[tuple[str, str, str, str, str]] = []
        for pos in (1000, 1550):
            sample_bases[pos - 1] = {"A": "C", "C": "G", "G": "T", "T": "A"}[
                ref[pos - 1]
            ]
            calls.append(("chr1", str(pos), ref[pos - 1], sample_bases[pos - 1], "1/1"))
        write_fasta(staging / "ref.fa", {"chr1": ref})
        lines = [
            "@HD\tVN:1.6\tSO:unsorted",
            "@SQ\tSN:chr1\tLN:3000",
            "@RG\tID:rg\tSM:S",
        ]
        for i, start in enumerate(range(500, 2400, 5)):
            lines.append(
                f"r{i}\t{16 if i % 2 else 0}\tchr1\t{start}\t60\t100M\t*\t0\t0\t"
                f"{''.join(sample_bases[start - 1 : start + 99])}\t{'I' * 100}\tRG:Z:rg"
            )
        sam_to_bam(lines, staging / "s.bam")
        (staging / "s.sam").unlink(missing_ok=True)
        (staging / "calls.tsv").write_text(
            "\n".join("\t".join(row) for row in calls) + "\n",
            encoding="utf-8",
        )

    root = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "calling-reference-snp-sample"),
        b"default-snp-sample-bam-v3",
        source_files=(_THIS_FILE,),
        tools=(samtools,),
        names=(*_SNP_SAMPLE_FILES, "calls.tsv"),
        build=_build,
    )
    calls = tuple(
        tuple(line.split("\t"))
        for line in (root / "calls.tsv").read_text(encoding="utf-8").splitlines()
        if line
    )
    return (root, calls)


def _materialize_snp_sample(
    template: _SnpSampleTemplate, work: Path, *, with_cram: bool = False
) -> Namespace:
    root, calls = template
    work.mkdir(parents=True, exist_ok=True)
    for name in _SNP_SAMPLE_FILES:
        shutil.copy2(root / name, work / name)
    ref = work / "ref.fa"
    bam = work / "s.bam"
    cram: str | None = None
    if with_cram:
        cram_path = work / "s.cram"
        samtools = get_tool_path("samtools")
        assert samtools is not None
        run_command(
            [samtools, "view", "-C", "-T", str(ref), "-o", str(cram_path), str(bam)]
        )
        run_command([samtools, "index", str(cram_path)])
        cram = str(cram_path)
    return Namespace(
        ref=str(ref),
        bam=str(bam),
        cram=cram,
        calls=list(calls),
    )


@pytest.mark.parametrize("kind", ["bam", "cram"])
@pytest.mark.parametrize("sequences", [{"chr1": "A" * 2999}, {"1": "A" * 3000}])
def test_wrong_reference_851_fails_before_calling(
    tmp_path, _snp_sample_template, kind, sequences
):
    sample = _materialize_snp_sample(
        _snp_sample_template, tmp_path, with_cram=(kind == "cram")
    )
    wrong = write_fasta(tmp_path / "wrong.fa", sequences)
    output = tmp_path / "calls"
    result = api.call.small(
        api.CallSmallParams(
            input=Path(getattr(sample, kind)),
            ref=wrong,
            outdir=output,
            region="chr1:900-1100",
            ploidy="2",
            threads=1,
        ),
        check=False,
    )
    assert result.status == "failed"
    assert "Incompatible calling reference" in str(result.error)
    assert not (output / "snps.vcf.gz").exists()


def test_chry_only_alignment_conflicts_with_requested_build(tmp_path):
    bam = sam_to_bam(["@SQ\tSN:chrY\tLN:57227415"], tmp_path / "y.bam")
    fasta = tmp_path / "y.fa"
    Path(f"{fasta}.fai").write_text("chrY\t57227415\t6\t60\t61\n", encoding="ascii")
    with pytest.raises(WGSExtractError, match="alignment header is hg38"):
        validate_calling_reference(
            bam, str(fasta), check_assembly=True, assembly="GRCh37"
        )


def test_wrong_reference_851_accepts_alignment_subset(tmp_path):
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 100, "chr2": "C" * 50})
    bam = sam_to_bam(["@SQ\tSN:chr1\tLN:100"], tmp_path / "subset.bam")
    validate_calling_reference(bam, str(fasta))


def test_wrong_reference_851_rejects_same_length_md5_when_available(
    tmp_path, _snp_sample_template
):
    sample = _materialize_snp_sample(_snp_sample_template, tmp_path, with_cram=True)
    wrong = write_fasta(tmp_path / "wrong.fa", {"chr1": "A" * 3000})
    run_command(["samtools", "dict", "-o", str(tmp_path / "wrong.dict"), str(wrong)])
    with pytest.raises(WGSExtractError, match="sequence MD5 differs"):
        validate_calling_reference(sample.cram, str(wrong))


def test_wrong_reference_851_accepts_matching_ordinary_gzip(
    tmp_path, _snp_sample_template
):
    sample = _materialize_snp_sample(_snp_sample_template, tmp_path)
    compressed = tmp_path / "ordinary.fa.gz"
    compressed.write_bytes(gzip.compress(Path(sample.ref).read_bytes()))
    validate_calling_reference(sample.bam, str(compressed))
    assert not Path(str(compressed) + ".fai").exists()


def test_wrong_reference_851_gzip_md5_is_checked_without_dictionary_file(
    tmp_path, _snp_sample_template
):
    sample = _materialize_snp_sample(_snp_sample_template, tmp_path, with_cram=True)
    wrong = tmp_path / "ordinary.fa.gz"
    wrong.write_bytes(gzip.compress(b">chr1\n" + b"A" * 3000 + b"\n"))
    with pytest.raises(WGSExtractError, match="sequence MD5 differs"):
        validate_calling_reference(sample.cram, str(wrong))


def test_wrong_reference_851_structural_subset_still_checks_shared_lengths(tmp_path):
    fasta = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 100})
    bam = sam_to_bam(
        ["@SQ\tSN:chr1\tLN:101", "@SQ\tSN:chrUn_decoy\tLN:50"], tmp_path / "subset.bam"
    )
    with pytest.raises(WGSExtractError, match="input length 101"):
        validate_calling_reference(bam, str(fasta), allow_reference_subset=True)


def _standalone_fasta(tmp_path, sample, header: str) -> Path:
    """The sample's reference copied outside any library under a name that
    names no build, with ``header`` as its header line."""
    sequence = Path(sample.ref).read_text(encoding="utf-8").splitlines()[1]
    fasta = tmp_path / "standalone" / "genome.fa"
    fasta.parent.mkdir()
    fasta.write_text(f">{header}\n{sequence}\n", encoding="utf-8")
    return fasta


def test_ploidy_825_comes_from_a_standalone_fasta_dictionary(
    tmp_path, _snp_sample_template
):
    # The GUI guessed --ploidy from the FASTA's name in a wrapper script, so a
    # FASTA outside a library whose name names no build could not be called.
    sample = _materialize_snp_sample(_snp_sample_template, tmp_path)
    fasta = _standalone_fasta(tmp_path, sample, "chr1")
    dictionary = fasta.with_suffix(".dict")
    run_command(["samtools", "dict", "-a", "GRCh37", "-o", str(dictionary), str(fasta)])
    output = tmp_path / "calls"
    api.call.small(
        api.CallSmallParams(input=Path(sample.bam), ref=fasta, outdir=output, threads=1)
    )
    vcf = output / f"{Path(sample.bam).stem}_snp.vcf.gz"
    assert vcf_calls(vcf) == sample.calls
    header_lines = run_command(
        ["bcftools", "view", "-h", str(vcf)], capture_output=True
    ).stdout
    call_command = next(
        line for line in header_lines.splitlines() if "bcftools_callCommand" in line
    )
    # contract: the build's sex-chromosome ploidy table is what the calls assume.
    assert "--ploidy GRCh37" in call_command


def test_1346_snp_does_not_use_a_ploidy_table_from_the_reference_folder_name(
    tmp_path, _snp_sample_template
):
    sample = _materialize_snp_sample(_snp_sample_template, tmp_path / "sample")
    library = tmp_path / "hg38"
    fasta = write_fasta(
        library / "reference.fa",
        {"chr1": Path(sample.ref).read_text(encoding="utf-8").splitlines()[1]},
    )
    (library / "ploidy_hg38.txt").write_text("* * * * 1\n", encoding="utf-8")
    output = tmp_path / "calls"
    params = api.CallSmallParams(
        input=Path(sample.bam), ref=library, outdir=output, threads=1
    )

    result = api.call.small(params, check=False)

    assert result.status == "failed"
    assert "not confirmed" in str(result.error)
    assert "reference build: unknown" in str(result.error)
    assert "--ploidy-file" in str(result.error)
    assert not (output / f"{Path(sample.bam).stem}_snp.vcf.gz").exists()

    api.call.small(
        api.CallSmallParams(
            input=Path(sample.bam), ref=fasta, outdir=output, ploidy="2"
        )
    )
    assert vcf_calls(output / f"{Path(sample.bam).stem}_snp.vcf.gz") == sample.calls


def test_ploidy_825_still_required_when_a_fasta_names_no_build(
    tmp_path, _snp_sample_template
):
    sample = _materialize_snp_sample(_snp_sample_template, tmp_path)
    result = api.call.small(
        api.CallSmallParams(
            input=Path(sample.bam),
            ref=_standalone_fasta(tmp_path, sample, "chr1"),
            outdir=tmp_path / "calls",
            threads=1,
        ),
        check=False,
    )
    assert result.status == "failed"
    assert "--ploidy" in str(result.error)
