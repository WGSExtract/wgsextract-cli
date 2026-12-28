"""`vcf trio` from the proband's, mother's and father's VCFs, and `vcf filter`."""

import gzip
import logging
import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    _pysam,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import caller_output_names, needs_htslib
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index as bgzip_index,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index_text,
    fast_parse_and_dispatch,
    read_vcf_gt,
    read_vcf_ids,
    read_vcf_info,
    read_vcf_rows,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from wgsextract_cli.commands.vcf import filter_trio
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _resolve_cacheable_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved_tool(
    exe: str, expected: Path | None, env: Mapping[str, str] | None = None
) -> bool:
    if expected is None:
        return False
    path_env = env.get("PATH") if isinstance(env, Mapping) else None
    candidate = (
        shutil.which(exe, path=path_env)
        if os.sep not in exe and "/" not in exe
        else exe
    )
    if not candidate:
        return False
    try:
        return Path(candidate).resolve() == expected
    except OSError:
        return False


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if not isinstance(proc, _CompletedProcess)
            and isinstance(getattr(proc, "pid", None), int)
            and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)


def _run_trio_pysam_query(
    cmd: list[str],
    bcftools_path: Path | None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str] | None:
    """In-process libhts (pysam) handler for read-only bcftools view -H and
    the gVCF-detection query used repeatedly across trio runs."""
    if _pysam is None or len(cmd) < 3:
        return None
    if not _matches_resolved_tool(cmd[0], bcftools_path, env):
        return None
    args = cmd[1:]

    # bcftools view -H <path>
    if len(args) == 3 and args[0] == "view" and args[1] == "-H":
        target = args[2]
        if target == "-" or not Path(target).is_file():
            return None
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(target) as vf:
                    return (0, "".join(str(rec) for rec in vf), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)

    # bcftools query --allow-undef-tags -f "%POS\t%ALT\t%INFO/END\n" [-r REGION] <path>
    if (
        len(args) in (5, 7)
        and args[0] == "query"
        and args[1] == "--allow-undef-tags"
        and args[2] == "-f"
        and args[3] == "%POS\t%ALT\t%INFO/END\n"
    ):
        region: str | None = None
        if len(args) == 7:
            if args[4] != "-r":
                return None
            region = args[5]
            target = args[6]
        else:
            target = args[4]
        if target == "-" or not Path(target).is_file():
            return None
        if region is not None and not Path(f"{target}.tbi").is_file():
            return None
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(target) as vf:
                    if region is not None:
                        chrom = region.split(":", 1)[0]
                        if chrom not in vf.header.contigs:
                            return (0, "", "")
                        records = vf.fetch(region=region)
                    else:
                        records = vf
                    lines: list[str] = []
                    for rec in records:
                        cols = str(rec).rstrip("\r\n").split("\t")
                        end_val = read_vcf_info(cols).get("END", ".") or "."
                        lines.append(f"{cols[1]}\t{cols[4]}\t{end_val}\n")
                    return (0, "".join(lines), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)

    return None


class _ContextCompletedProcess(_CompletedProcess):
    """Context-manager-capable completed process handle for ``with popen(...)``."""

    def __enter__(self) -> "_ContextCompletedProcess":
        return self

    def __exit__(self, *_exc: object) -> None:
        for stream in (self.stdout, self.stderr):
            if stream is not None:
                stream.close()


@pytest.fixture(autouse=True)
def _fast_trio_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    if _pysam is None:
        return
    # Pre-resolve before installing any ProcessRegistry.spawn hook so tool
    # discovery never re-enters _pixi_environments' lock during spawn.
    bcftools_path = _resolve_cacheable_tool("bcftools")
    tabix_path = _resolve_cacheable_tool("tabix")
    if bcftools_path is None and tabix_path is None:
        return
    _install_safe_terminate(monkeypatch)
    real_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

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
        env = kwargs.get("env")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if (
            len(cmd_list) >= 2
            and cmd_list[1:] != ["--version"]
            and same_cwd
            and compatible_stdin
        ):
            is_bcftools = _matches_resolved_tool(cmd_list[0], bcftools_path, env)
            is_tabix = not is_bcftools and _matches_resolved_tool(
                cmd_list[0], tabix_path, env
            )
            if is_bcftools:
                result = _run_trio_pysam_query(cmd_list, bcftools_path, env)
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
                        stdout_target,
                        stdout_text,
                        text=text,
                        fallback_stream=None,
                    )
                    err_stream, err_data = _deliver_stream(
                        stderr_target,
                        stderr_text,
                        text=text,
                        fallback_stream=None,
                    )
                    return _ContextCompletedProcess(
                        cmd_list,
                        code,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
            if is_bcftools or is_tabix:
                return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return real_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


HEADER = (
    "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100000>\n"
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
)


def _vcf(
    path: Path,
    rows: list[str],
    sample: str = "S",
    header: str = "",
    chrom: str = "chr1",
    length: int = 100000,
    md5: str | None = None,
) -> str:
    """A bgzipped, indexed single-sample VCF on chr1; rows are
    'POS ID REF ALT GT:GQ', tab-separated, with INFO given as '.'."""
    body = []
    for row in rows:
        pos, vid, ref, alt, fmt = row.split()
        info = "."
        if "|END=" in fmt:  # a gVCF reference block
            fmt, info = fmt.split("|")
        body.append(
            f"{chrom}\t{pos}\t{vid}\t{ref}\t{alt}\t50\tPASS\t{info}\tGT:GQ\t{fmt}"
        )
    contig = f"ID={chrom},length={length}" + (f",md5={md5}" if md5 else "")
    text = (
        HEADER.replace("ID=chr1,length=100000", contig)
        + header
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        + "".join(line + "\n" for line in body)
    )
    return fast_bgzip_index_text(path, text)


def _ids(vcf: str | Path, region: str | None = None) -> list[str]:
    """IDs of the records, of those in region (read through the index)."""
    return read_vcf_ids(vcf, region=region)


def _trio(tmp_path: Path, child: list[str], mother: list[str], father: list[str]):
    return (
        _vcf(tmp_path / "child.vcf.gz", child),
        _vcf(tmp_path / "mother.vcf.gz", mother),
        _vcf(tmp_path / "father.vcf.gz", father),
    )


def _run_trio(files, outdir: Path, *extra: str) -> None:
    child, mother, father = files
    run_wgsextract(
        "vcf", "trio", "--proband", child, "--mother", mother, "--father", father,
        "--outdir", str(outdir), *extra,
    )  # fmt: skip


def test_trio_modes_report_their_inheritance_patterns(tmp_path):
    files = _trio(
        tmp_path,
        child=[
            "100 denovo A G 0/1:99",
            "200 inherited A G 0/1:99",
            "300 recessive A G 1/1:99",
            "400 comphet_mother A G 0/1:99",
            "500 comphet_father A G 0/1:99",
        ],
        mother=[
            "100 . A . 0/0:99",
            "200 . A G 1/1:99",
            "300 . A G 0/1:99",
            "400 . A G 0/1:99",
            "500 . A . 0/0:99",
        ],
        father=[
            "100 . A . 0/0:99",
            "200 . A . 0/0:99",
            "300 . A G 0/1:99",
            "400 . A . 0/0:99",
            "500 . A G 0/1:99",
        ],
    )
    _run_trio(files, tmp_path / "out", "--mode", "all")

    out = tmp_path / "out"
    assert _ids(out / "trio_denovo.vcf.gz") == ["denovo"]
    assert _ids(out / "trio_recessive.vcf.gz") == ["recessive"]
    assert _ids(out / "trio_comphet.vcf.gz") == ["comphet_mother", "comphet_father"]
    # The VCF path neither clusters nor leaves its merge behind.
    assert caller_output_names(out) == [
        f"trio_{m}.vcf.gz{s}"
        for m in (
            "comphet",
            "comphet_inconclusive",
            "denovo",
            "denovo_inconclusive",
            "recessive",
        )
        for s in ("", ".tbi")
    ]


def test_a_hom_ref_child_is_not_recessive(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 hom_alt A G 1/1:99", "200 hom_ref A G 0/0:99"],
        mother=["100 . A G 0/1:99", "200 . A G 0/1:99"],
        father=["100 . A G 0/1:99", "200 . A G 0/1:99"],
    )
    _run_trio(files, tmp_path / "out", "--mode", "recessive")
    assert _ids(tmp_path / "out" / "trio_recessive.vcf.gz") == ["hom_alt"]


@pytest.mark.parametrize("input_option", ["--vcf-input", "--input"])
def test_trio_defaults_to_denovo_in_wgse_beside_the_proband_input(
    tmp_path, input_option
):
    child, mother, father = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    run_wgsextract(
        "vcf", "trio", input_option, child, "--mother", mother, "--father", father
    )
    assert _ids(tmp_path / "WGSEv6" / "trio_denovo.vcf.gz") == ["denovo"]
    assert not (tmp_path / "WGSEv6" / "trio_recessive.vcf.gz").exists()


@pytest.mark.parametrize(
    "selected", ["input", "vcf-input", "vcf-input-default", "proband"]
)
def test_trio_proband_precedence_includes_explicit_input_and_configured_default(
    tmp_path, monkeypatch, selected
):
    child, mother, father = _trio(
        tmp_path,
        child=["100 chosen A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    default = _vcf(tmp_path / "default.vcf.gz", ["100 wrong A G 0/1:99"])
    monkeypatch.setitem(
        settings,
        "default_input_vcf",
        child if selected == "vcf-input-default" else default,
    )
    options = ["--input", child if selected == "input" else default]
    if selected in {"vcf-input", "vcf-input-default"}:
        options += ["--vcf-input", child]
    elif selected == "proband":
        options += ["--vcf-input", default, "--proband", child]
    run_wgsextract(
        "vcf", "trio", *options, "--mother", mother, "--father", father,
        "--outdir", str(tmp_path / "out"),
    )  # fmt: skip
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["chosen"]


def test_api_trio_reads_only_the_proband_it_is_given(tmp_path):
    # PR #452 review: an explicit proband beside a stale `input` failed the
    # API's input check on the unused file, and recorded it as an input.
    from wgsextract_cli import api

    child, mother, father = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    result = api.vcf.trio(
        api.VcfTrioParams(
            proband=Path(child),
            input=tmp_path / "missing.bam",
            mother=Path(mother),
            father=Path(father),
            outdir=tmp_path / "out",
        )
    )
    assert result.status == "ok"
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["denovo"]
    assert "missing.bam" not in {Path(i.path).name for i in result.inputs}


def test_trio_region_limits_the_merge(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 left A G 0/1:99", "5000 right A G 0/1:99"],
        mother=["100 . A . 0/0:99", "5000 . A . 0/0:99"],
        father=["100 . A . 0/0:99", "5000 . A . 0/0:99"],
    )
    _run_trio(files, tmp_path / "out", "--region", "1:5,000")
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["right"]


def test_rerunning_trio_replaces_the_old_output_and_index(tmp_path):
    first = _trio(
        tmp_path,
        child=["100 first A G 0/1:99"],
        mother=["100 . A . 0/0:99"],
        father=["100 . A . 0/0:99"],
    )
    _run_trio(first, tmp_path / "out")
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second = _trio(
        second_dir,
        child=["90000 second A G 0/1:99"],
        mother=["90000 . A . 0/0:99"],
        father=["90000 . A . 0/0:99"],
    )
    _run_trio(second, tmp_path / "out")
    # A stale index would still point into the first run's file.
    denovo = tmp_path / "out" / "trio_denovo.vcf.gz"
    assert _ids(denovo, "chr1:89000-91000") == ["second"]


def test_trio_failed_inconclusive_write_preserves_prior_pairs(tmp_path, monkeypatch):
    out = tmp_path / "out"
    parents = ["100 . A . 0/0:99"]
    files = _trio(tmp_path, ["100 first A G 0/1:99"], parents, parents)
    _run_trio(files, out)
    before = {p: p.read_bytes() for p in out.glob("trio_denovo*.vcf.gz*")}
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    rerun = _trio(second_dir, ["100 second A G 0/1:99"], parents, parents)
    run = filter_trio.run_command

    def fail_inconclusive(cmd, **options):
        if cmd[:3] == ["bcftools", "view", "-i"]:
            path = Path(cmd[cmd.index("-o") + 1])
            if path.name.endswith("_inconclusive.vcf.gz"):
                path.write_bytes(b"partial")
                raise OSError("disk full")
        return run(cmd, **options)

    monkeypatch.setattr(filter_trio, "run_command", fail_inconclusive)
    with pytest.raises((OSError, WGSExtractError), match="disk full"):
        _run_trio(rerun, out)
    assert {p: p.read_bytes() for p in out.glob("trio_denovo*.vcf.gz*")} == before


def test_trio_needs_all_three_and_samples(tmp_path):
    child = _vcf(tmp_path / "child.vcf.gz", ["100 x A G 0/1:99"])
    with pytest.raises(WGSExtractError, match="--proband.*--vcf-input.*--input"):
        run_wgsextract("vcf", "trio", "--mother", child, "--father", child)
    with pytest.raises(WGSExtractError, match="--mother, and --father"):
        run_wgsextract("vcf", "trio", "--proband", child, "--mother", child)

    sites_only = tmp_path / "sites.vcf"
    sites_only.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t100\t.\tA\tG\t50\t.\t.\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="no samples"):
        run_wgsextract(
            "vcf", "trio", "--proband", child, "--mother", str(sites_only),
            "--father", child, "--outdir", str(tmp_path / "out"),
        )  # fmt: skip
    # The plain VCF is bgzipped to be read, but never beside itself: the
    # folder holding a user's inputs is not written.
    assert not list(tmp_path.glob("sites.vcf.*"))


def test_trio_reports_high_impact_counts_when_annotated(tmp_path, caplog):
    csq = (
        '##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence '
        'annotations from Ensembl VEP. Format: Allele|IMPACT">\n'
    )
    child = tmp_path / "child.vcf"
    child.write_text(
        HEADER
        + csq
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "chr1\t100\thigh\tA\tG\t50\tPASS\tCSQ=G|HIGH\tGT:GQ\t0/1:99\n"
        + "chr1\t200\tlow\tA\tG\t50\tPASS\tCSQ=G|LOW\tGT:GQ\t0/1:99\n",
        encoding="utf-8",
    )
    parent = ["100 . A . 0/0:99", "200 . A . 0/0:99"]
    files = (
        bgzip_index(child),
        _vcf(tmp_path / "mother.vcf.gz", parent),
        _vcf(tmp_path / "father.vcf.gz", parent),
    )
    with caplog.at_level(logging.INFO):
        _run_trio(files, tmp_path / "out")
    assert "DENOVO results: 2 total variants, 1 HIGH impact" in caplog.text


def _many(start: int, gt: str) -> list[str]:
    return [f"{start + 10 * i} v{i} A G {gt}" for i in range(120)]


@pytest.mark.parametrize(
    ("mother_gq", "count", "warned"),
    [
        (5, 120, True),  # GQ-0-like reference calls: inherited variants slip in
        (99, 120, False),  # confident reference calls
        (5, 99, True),  # even one weak reference cannot establish inheritance
    ],
)
def test_838_weak_parental_reference_is_inconclusive_not_denovo(
    tmp_path, caplog, mother_gq, count, warned
):
    child = [f"{100 + 10 * i} v{i} A G 0/1:99" for i in range(count)]
    mother = [f"{100 + 10 * i} . A . 0/0:{mother_gq}" for i in range(count)]
    father = [f"{100 + 10 * i} . A . 0/0:99" for i in range(count)]
    with caplog.at_level(logging.WARNING):
        _run_trio(_trio(tmp_path, child, mother, father), tmp_path / "out")
    assert len(_ids(tmp_path / "out" / "trio_denovo.vcf.gz")) == (
        0 if warned else count
    )
    assert len(_ids(tmp_path / "out" / "trio_denovo_inconclusive.vcf.gz")) == (
        count if warned else 0
    )
    assert ("inconclusive inheritance" in caplog.text) == warned
    if warned:
        assert f"{count:,} denovo candidates" in caplog.text


def test_parental_reference_block_starting_at_the_site_counts_as_reference(
    tmp_path,
):
    # A gVCF block that begins at the child's variant merges as the parent's 0/0.
    files = _trio(
        tmp_path,
        child=["1000 denovo A G 0/1:99"],
        mother=["1000 . A <NON_REF> 0/0:99|END=2000"],
        father=["1000 . A <NON_REF> 0/0:99|END=2000"],
    )
    _run_trio(files, tmp_path / "out")
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["denovo"]


def test_838_sparse_parent_vcf_is_inconclusive_in_denovo_and_comphet(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 denovo A G 0/1:99", "200 comphet A G 0/1:99"],
        # Variants-only VCFs: no hom-ref records.
        mother=["200 . A G 0/1:99"],
        father=["900 . C T 0/1:99"],
    )
    _run_trio(files, tmp_path / "out", "--mode", "all")
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == []
    assert _ids(tmp_path / "out" / "trio_comphet.vcf.gz") == []
    assert _ids(tmp_path / "out" / "trio_denovo_inconclusive.vcf.gz") == ["denovo"]
    assert _ids(tmp_path / "out" / "trio_comphet_inconclusive.vcf.gz") == [
        "denovo",
        "comphet",
    ]


@pytest.mark.parametrize("gt", ["./.", "0/.", "./1", "0/0"])
@pytest.mark.parametrize("gq", [".", "5", "99"])
def test_838_missing_partial_or_unassessed_parent_is_reported_inconclusive(
    tmp_path, gt, gq
):
    from wgsextract_cli import api
    from wgsextract_cli.core import personal_report

    child, mother, father = _trio(
        tmp_path,
        child=["100 candidate A G 0/1:99"],
        mother=[f"100 . A G {gt}:{gq}"],
        father=["100 . A . 0/0:99"],
    )
    out = tmp_path / "out"
    result = api.vcf.trio(
        api.VcfTrioParams(
            proband=Path(child), mother=Path(mother), father=Path(father), outdir=out
        )
    )
    confident = gt == "0/0" and gq == "99"
    assert result.status == "ok"
    assert _ids(out / "trio_denovo.vcf.gz") == (["candidate"] if confident else [])
    unresolved = out / "trio_denovo_inconclusive.vcf.gz"
    assert _ids(unresolved) == ([] if confident else ["candidate"])
    if not confident:
        assert result.metrics["denovo_inconclusive_variants"] == 1
        assert "inconclusive_parent_genotypes" in {w.code for w in result.warnings}
        query = [
            read_vcf_gt(row, i)
            for row in read_vcf_rows(unresolved)
            for i in range(len(row) - 9)
        ]
        assert query == ["0/1", gt, "0/0"]
        report = personal_report.build_report(out)
        assert "inconclusive inheritance" in personal_report.render_markdown(report)


def test_a_parents_other_allele_does_not_hide_a_denovo(tmp_path):
    files = _trio(
        tmp_path,
        child=["100 denovo A T 0/1:99"],
        mother=["100 . A G 0/1:99"],
        father=["100 . A . 0/0:99"],
    )
    _run_trio(files, tmp_path / "out", "--mode", "all")
    assert _ids(tmp_path / "out" / "trio_comphet.vcf.gz") == []
    assert _ids(tmp_path / "out" / "trio_denovo.vcf.gz") == ["denovo"]


@pytest.mark.parametrize("selection", ["correct", "implicit", "absent", "duplicate"])
def test_1897_joint_vcf_roles_follow_selected_sample_names(
    tmp_path: Path, selection: str
) -> None:
    plain = tmp_path / "family.vcf"
    plain.write_text(
        HEADER
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tDAD\tKID\tMOM\n"
        + "chr1\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT:GQ\t0/0:99\t0/1:99\t0/0:99\n",
        encoding="utf-8",
    )
    family = bgzip_index(plain)
    files = (family, family, family)
    out = tmp_path / "out"
    args = [
        "--proband-sample", "KID", "--mother-sample", "MOM", "--father-sample", "DAD",
    ]  # fmt: skip
    if selection == "correct":
        import json

        fast_parse_and_dispatch([
            "vcf", "trio", "--proband", family, "--mother", family, "--father", family,
            "--outdir", str(out), *args,
        ])  # fmt: skip
        assert _ids(out / "trio_denovo.vcf.gz") == ["candidate"]
        metrics = json.loads(
            (out / "manifests" / "trio.manifest.json").read_text(encoding="utf-8")
        )["metrics"]
        assert [metrics[f"{role}_sample"] for role in ("proband", "mother", "father")] == [
            "KID", "MOM", "DAD",
        ]  # fmt: skip
        return
    if selection == "implicit":
        args = args[2:]
        message = "--proband-sample"
    elif selection == "absent":
        args[1] = "UNKNOWN"
        message = "no sample named 'UNKNOWN'"
    else:
        args[1] = "MOM"
        message = "select the same sample 'MOM'"
    with pytest.raises(WGSExtractError, match=message):
        _run_trio(files, out, *args)
    assert not (out / "trio_denovo.vcf.gz").exists()


def test_1897_failed_child_calls_do_not_enter_denovo_file_or_count(
    tmp_path: Path,
) -> None:
    from wgsextract_cli import api

    child_rows = [
        ("passing", "PASS", "0/1:99:PASS"),
        ("site_failed", "LowQual", "0/1:99:PASS"),
        ("genotype_failed", "PASS", "0/1:99:LowQual"),
        ("partial", "PASS", "./1:99:PASS"),
        ("no_call", "PASS", "./.:99:PASS"),
        ("weak", "PASS", "0/1:1:PASS"),
        ("no_gq", "PASS", "0/1:.:PASS"),
        ("parent_failed_site", "PASS", "0/1:99:PASS"),
        ("site_not_filtered", ".", "0/1:99:."),
    ]
    files = {}
    for role in ("proband", "mother", "father"):
        plain = tmp_path / f"{role}.vcf"
        rows = []
        for pos, (vid, site_filter, fmt) in enumerate(child_rows, start=100):
            if role != "proband":
                site_filter = (
                    "LowQual"
                    if role == "mother" and vid == "parent_failed_site"
                    else "PASS"
                )
                vid, fmt = ".", "0/0:99:PASS"
            rows.append(
                f"chr1\t{pos}\t{vid}\tA\tG\t50\t{site_filter}\t.\tGT:GQ:FT\t{fmt}\n"
            )
        plain.write_text(
            HEADER.replace("ID=GQ,Number=1", "Number=1,ID=GQ")
            + '##FILTER=<ID=LowQual,Description="Low quality">\n'
            + '##FORMAT=<Number=1,ID=FT,Type=String,Description="Genotype filter">\n'
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + "".join(rows),
            encoding="utf-8",
        )
        files[role] = Path(bgzip_index(plain))
    out = tmp_path / "out"
    result = api.vcf.trio(
        api.VcfTrioParams(
            outdir=out,
            proband=files["proband"],
            mother=files["mother"],
            father=files["father"],
        )
    )
    assert _ids(out / "trio_denovo.vcf.gz") == ["passing", "site_not_filtered"]
    assert result.metrics["denovo_variants"] == 2
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == ["parent_failed_site"]


# --- vcf filter -----------------------------------------------------------------


def test_filter_keeps_the_region_and_expression_outside_gaps(tmp_path):
    vcf = _vcf(
        tmp_path / "s.vcf.gz",
        [
            "100 low_qual_gt A G 0/1:5",
            "150 in_gap A G 0/1:99",
            "300 kept A G 0/1:99",
            "90000 outside A G 0/1:99",
        ],
    )
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 100000 + "\n", encoding="utf-8")
    (tmp_path / "ref_nbin.csv").write_text(
        "#SN\tBinID\tStart\tSize\nchr1\t1\t139\t20\nmalformed line\n"
        "chr1\t2\tnot-a-number\t5\n",
        encoding="utf-8",
    )
    run_wgsextract(
        "vcf", "filter", "--vcf-input", vcf, "--ref", str(ref), "--region",
        "chr1:1-1000", "--expr", "GQ>=20", "--exclude-near-gaps",
        "--outdir", str(tmp_path / "out"),
    )  # fmt: skip
    assert _ids(tmp_path / "out" / "filtered.vcf.gz") == ["kept"]


def test_filter_without_gap_sidecar_warns_and_keeps_everything(tmp_path, caplog):
    vcf = _vcf(tmp_path / "s.vcf.gz", ["150 a A G 0/1:99"])
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 1000 + "\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        run_wgsextract(
            "vcf", "filter", "--vcf-input", vcf, "--ref", str(ref),
            "--exclude-near-gaps", "--outdir", str(tmp_path / "out"),
        )  # fmt: skip
    assert "_nbin.csv) not found" in caplog.text
    assert _ids(tmp_path / "out" / "filtered.vcf.gz") == ["a"]


def test_rerunning_filter_replaces_the_index(tmp_path):
    vcf = _vcf(tmp_path / "s.vcf.gz", ["100 left A G 0/1:99", "90000 right A G 0/1:99"])
    out = tmp_path / "out"
    for region in ("chr1:1-1000", "chr1:89000-91000"):
        run_wgsextract(
            "vcf", "filter", "--vcf-input", vcf, "--region", region,
            "--outdir", str(out),
        )  # fmt: skip
    assert _ids(out / "filtered.vcf.gz", "chr1:89000-91000") == ["right"]


@pytest.mark.parametrize("genotype", ["./.:99", "0/.:99", "0/0:5", "0/0:."])
def test_838_covering_gvcf_parent_block_preserves_inconclusive_state(
    tmp_path, genotype
):
    from tests.htslib_helpers import write_fasta

    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "T" * 1200})
    block = '##ALT=<ID=NON_REF,Description="Any other allele">\n'
    child = _vcf(tmp_path / "child.vcf.gz", ["500 candidate T A 0/1:50"], length=1200)
    parents = [
        _vcf(
            tmp_path / f"{role}.vcf.gz",
            [f"100 . T <NON_REF> {gt}|END=1000"],
            header=block,
            length=1200,
        )
        for role, gt in (("mother", genotype), ("father", "0/0:99"))
    ]
    out = tmp_path / "out"
    _run_trio((child, *parents), out, "--ref", str(ref))
    assert _ids(out / "trio_denovo.vcf.gz") == []
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == ["candidate"]


def test_838_parent_without_gq_field_is_unassessed(tmp_path):
    files = []
    for role, gt in (("child", "0/1"), ("mother", "0/0"), ("father", "0/0")):
        plain = tmp_path / f"{role}.vcf"
        plain.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100000>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            f"chr1\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT\t{gt}\n",
            encoding="utf-8",
        )
        files.append(bgzip_index(plain))
    out = tmp_path / "out"
    _run_trio(files, out)
    assert _ids(out / "trio_denovo.vcf.gz") == []
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == ["candidate"]


@pytest.mark.parametrize("parent_filter", ["PASS", ".", "LowDP", "LowDP;LowGQ"])
def test_838_filtered_parent_is_inconclusive_despite_high_gq(tmp_path, parent_filter):
    files = []
    for role, genotypes, ft in (
        ("child", ("0/1", "0/1"), "PASS"),
        ("mother", ("0/0", "0/1"), parent_filter),
        ("father", ("0/0", "0/0"), "PASS"),
    ):
        plain = tmp_path / f"{role}.vcf"
        plain.write_text(
            HEADER
            + '##FORMAT=<ID=FT,Number=1,Type=String,Description="Genotype filter">\n'
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + "".join(
                f"chr1\t{pos}\t{vid}\tA\tG\t50\tPASS\t.\tGT:GQ:FT\t{gt}:99:{ft}\n"
                for pos, vid, gt in zip(
                    (100, 200), ("denovo", "comphet"), genotypes, strict=True
                )
            ),
            encoding="utf-8",
        )
        files.append(bgzip_index(plain))
    out = tmp_path / "out"
    _run_trio(files, out, "--mode", "all")
    passed = parent_filter in ("PASS", ".")
    assert _ids(out / "trio_denovo.vcf.gz") == (["denovo"] if passed else [])
    assert _ids(out / "trio_comphet.vcf.gz") == (["comphet"] if passed else [])
    assert _ids(out / "trio_denovo_inconclusive.vcf.gz") == (
        [] if passed else ["denovo", "comphet"]
    )
    assert _ids(out / "trio_comphet_inconclusive.vcf.gz") == (
        [] if passed else ["denovo", "comphet"]
    )


@pytest.mark.parametrize("alias", ["original", "prepared", "hardlink"])
def test_838_inconclusive_output_cannot_overwrite_a_trio_input(tmp_path, alias):
    import os

    files = list(
        _trio(
            tmp_path,
            child=["100 candidate A G 0/1:99"],
            mother=["100 . A G ./.:."],
            father=["100 . A G ./.:."],
        )
    )
    output = tmp_path / "trio_denovo_inconclusive.vcf.gz"
    if alias == "prepared":
        import gzip

        plain = output.with_suffix("")
        with gzip.open(files[0], "rt", encoding="utf-8") as source:
            plain.write_text(source.read(), encoding="utf-8")
        files[0] = str(plain)
    elif alias == "original":
        Path(files[0]).rename(output)
        Path(files[0] + ".tbi").rename(str(output) + ".tbi")
        files[0] = str(output)
    else:
        os.link(files[1], output)
    before = [Path(path).read_bytes() for path in files]
    if alias == "prepared":
        # A plain VCF's bgzipped copy is made in temporary work, not beside
        # it, so the output named like that copy overwrites no input.
        _run_trio(files, tmp_path)
        assert [Path(path).read_bytes() for path in files] == before
        assert _ids(output) == ["candidate"]
        return
    with pytest.raises(WGSExtractError, match="overwrite its input"):
        _run_trio(files, tmp_path)
    assert [Path(path).read_bytes() for path in files] == before
    assert _ids(files[0]) == ["candidate"]
    assert not (tmp_path / "trio_denovo.vcf.gz").exists()


@pytest.mark.parametrize(
    ("contig", "proband_prefix", "gvcf"),
    [
        ("11_KI270721v1_random", "chr", True),
        ("Un_KI270302v1", "chr", True),
        ("6_GL000250v2_alt", "", True),
        ("11_KI270721v1_random", "chr", False),
    ],
)
def test_trio_normalizes_parent_contigs_without_proband_records(
    tmp_path, contig, proband_prefix, gvcf
):
    from tests.htslib_helpers import write_fasta

    ref = write_fasta(
        tmp_path / "ref.fa", {"chr1": "T" * 1200, f"chr{contig}": "T" * 1200}
    )
    child = _vcf(
        tmp_path / "child.vcf.gz",
        ["500 dn T A 0/1:50"],
        header=f"##contig=<ID={proband_prefix}{contig},length=1200>\n",
        chrom=f"{proband_prefix}1",
        length=1200,
    )
    parents = []
    for role in ("mother", "father"):
        plain = tmp_path / f"{role}.vcf"
        alt, info = ("<*>", "END=1000") if gvcf else (".", ".")
        plain.write_text(
            HEADER.replace("ID=chr1,length=100000", "ID=1,length=1200")
            + f"##contig=<ID={contig},length=1200>\n"
            + ('##ALT=<ID=*,Description="Any other allele">\n' if gvcf else "")
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + f"1\t500\t.\tT\t{alt}\t50\tPASS\t{info}\tGT:GQ\t0/0:40\n"
            + f"{contig}\t100\t.\tT\t{alt}\t50\tPASS\t{info}\tGT:GQ\t0/0:40\n",
            encoding="utf-8",
        )
        parents.append(bgzip_index(plain, Path(str(plain) + ".gz")))
    out = tmp_path / "out"
    # #1895: a bare proband contig is renamed before the gVCF merge.
    region = ["--region", "chr1:500"] if not proband_prefix and gvcf else []
    _run_trio((child, *parents), out, *(["--ref", str(ref)] if gvcf else []), *region)
    output = out / "trio_denovo.vcf.gz"
    assert _ids(output) == ["dn"]
    query = "\n".join(
        " ".join([row[0], *(read_vcf_gt(row, i) for i in range(len(row) - 9))])
        for row in read_vcf_rows(output)
    )
    assert query == "chr1 0/1 0/0 0/0"
    with gzip.open(output, "rt", encoding="utf-8") as stream:
        header = "".join(line for line in stream if line.startswith("#"))
    assert f"##contig=<ID=chr{contig}," in header
    assert f"##contig=<ID={contig}," not in header


def _multi_contig_vcf(
    path: Path,
    contigs: list[tuple[str, int]],
    rows: list[str],
    sample: str = "S",
) -> str:
    """Multi-contig bgzipped/indexed single-sample VCF; rows are
    'CHROM POS ID REF ALT GT:GQ'."""
    contig_lines = "".join(
        f"##contig=<ID={name},length={length}>\n" for name, length in contigs
    )
    body = []
    for row in rows:
        chrom, pos, vid, ref, alt, fmt = row.split()
        body.append(f"{chrom}\t{pos}\t{vid}\t{ref}\t{alt}\t50\tPASS\t.\tGT:GQ\t{fmt}")
    text = (
        "##fileformat=VCFv4.2\n"
        + contig_lines
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        + "".join(line + "\n" for line in body)
    )
    return fast_bgzip_index_text(path, text)


def test_2639_trio_vcf_keeps_hemizygous_x_linked_calls(tmp_path: Path) -> None:
    """#2639: VCF trio keeps non-PAR X hemizygous calls (including maternal
    X-linked recessive in a son regardless of father's genotype) and rejects
    haploid calls on PAR X, autosomes, and chrM."""
    contigs = [("chr1", 248_956_422), ("chrX", 156_040_895), ("chrM", 16_569)]

    son_dir = tmp_path / "son"
    son_dir.mkdir()
    son_files = (
        _multi_contig_vcf(
            son_dir / "child.vcf.gz",
            contigs,
            [
                # PAR1 negative controls (inside GRCh38 PAR1 <= 2,781,479).
                "chrX 100000 par1_hemi_dn A G 1:99",
                "chrX 100100 par1_hemi_dn_weak A G 1:99",
                # Non-PAR X positive controls.
                "chrX 5000100 hemi_dn A G 1:99",
                "chrX 5000200 hemi_dn_weak A G 1:99",
                "chrX 5000300 xlinked_rec_ref_father A G 1:99",
                "chrX 5000400 xlinked_rec_alt_father A G 1:99",
                # PAR2 negative control (inside GRCh38 PAR2 >= 155,701,383).
                "chrX 155800000 par2_xlinked_rec A G 1:99",
                # Mitochondrial haploid negative controls.
                "chrM 100 chrm_hemi_dn A G 1:99",
                "chrM 200 chrm_hemi_dn_weak A G 1:99",
                "chrM 300 chrm_hemi_rec A G 1:99",
            ],
        ),
        _multi_contig_vcf(
            son_dir / "mother.vcf.gz",
            contigs,
            [
                "chrX 100000 . A . 0/0:99",
                "chrX 100100 . A . 0/0:5",
                "chrX 5000100 . A . 0/0:99",
                "chrX 5000200 . A . 0/0:5",
                "chrX 5000300 . A G 0/1:99",
                "chrX 5000400 . A G 0/1:99",
                "chrX 155800000 . A G 0/1:99",
                "chrM 100 . A . 0/0:99",
                "chrM 200 . A . 0/0:5",
                "chrM 300 . A G 0/1:99",
            ],
        ),
        _multi_contig_vcf(
            son_dir / "father.vcf.gz",
            contigs,
            [
                "chrX 100000 . A . 0:99",
                "chrX 100100 . A . 0:99",
                "chrX 5000100 . A . 0:99",
                "chrX 5000200 . A . 0:99",
                "chrX 5000300 . A . 0:99",
                "chrX 5000400 . A G 1:99",
                "chrX 155800000 . A . 0:99",
                "chrM 100 . A . 0/0:99",
                "chrM 200 . A . 0/0:99",
                "chrM 300 . A . 0/0:99",
            ],
        ),
    )
    son_out = son_dir / "out"
    _run_trio(son_files, son_out, "--mode", "all")
    assert _ids(son_out / "trio_denovo.vcf.gz") == ["hemi_dn"]
    assert _ids(son_out / "trio_denovo_inconclusive.vcf.gz") == ["hemi_dn_weak"]
    assert _ids(son_out / "trio_recessive.vcf.gz") == [
        "xlinked_rec_ref_father",
        "xlinked_rec_alt_father",
    ]

    daughter_dir = tmp_path / "daughter"
    daughter_dir.mkdir()
    daughter_files = (
        _multi_contig_vcf(
            daughter_dir / "child.vcf.gz",
            contigs,
            [
                # Autosomal haploid-father negative controls.
                "chr1 100 chr1_haploid_father_rec A G 1/1:99",
                "chr1 200 chr1_haploid_father_comphet A G 0/1:99",
                "chr1 300 chr1_haploid_father_uncertain A G 0/1:99",
                # PAR1 haploid-father negative controls.
                "chrX 100000 par1_haploid_father_rec A G 1/1:99",
                "chrX 100100 par1_haploid_father_comphet A G 0/1:99",
                "chrX 100200 par1_haploid_father_uncertain A G 0/1:99",
                # Non-PAR X positive controls and diploid hom-alt father negatives.
                "chrX 5000100 daughter_rec A G 1/1:99",
                "chrX 5000200 daughter_comphet_pat A G 0/1:99",
                "chrX 5000300 daughter_comphet_uncertain A G 0/1:99",
                "chrX 5000400 auto_hom_father_rec A G 1/1:99",
                "chrX 5000500 auto_hom_father_het A G 0/1:99",
            ],
        ),
        _multi_contig_vcf(
            daughter_dir / "mother.vcf.gz",
            contigs,
            [
                "chr1 100 . A G 0/1:99",
                "chr1 200 . A . 0/0:99",
                "chr1 300 . A G ./.:.",
                "chrX 100000 . A G 0/1:99",
                "chrX 100100 . A . 0/0:99",
                "chrX 100200 . A G ./.:.",
                "chrX 5000100 . A G 0/1:99",
                "chrX 5000200 . A . 0/0:99",
                "chrX 5000300 . A G ./.:.",
                "chrX 5000400 . A G 0/1:99",
                "chrX 5000500 . A . 0/0:99",
            ],
        ),
        _multi_contig_vcf(
            daughter_dir / "father.vcf.gz",
            contigs,
            [
                "chr1 100 . A G 1:99",
                "chr1 200 . A G 1:99",
                "chr1 300 . A G 1:99",
                "chrX 100000 . A G 1:99",
                "chrX 100100 . A G 1:99",
                "chrX 100200 . A G 1:99",
                "chrX 5000100 . A G 1:99",
                "chrX 5000200 . A G 1:99",
                "chrX 5000300 . A G 1:99",
                "chrX 5000400 . A G 1/1:99",
                "chrX 5000500 . A G 1/1:99",
            ],
        ),
    )
    daughter_out = daughter_dir / "out"
    _run_trio(daughter_files, daughter_out, "--mode", "all")
    assert _ids(daughter_out / "trio_recessive.vcf.gz") == ["daughter_rec"]
    assert _ids(daughter_out / "trio_comphet.vcf.gz") == ["daughter_comphet_pat"]
    assert _ids(daughter_out / "trio_comphet_inconclusive.vcf.gz") == [
        "daughter_comphet_uncertain"
    ]


def test_vcf_input_non_canonical_end_matches_bcftools(tmp_path: Path) -> None:
    """Non-canonical INFO/END values such as END=+20 must delegate to bcftools
    so gVCF classification stays identical to HTSlib."""
    from wgsextract_cli.core.utils import run_command
    from wgsextract_cli.core.vcf_input import is_gvcf

    vcf = tmp_path / "signed_end.vcf"
    vcf.write_text(
        HEADER
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "chr1\t10\t.\tA\t.\t50\tPASS\tEND=+20\tGT:GQ\t0/0:99\n",
        encoding="utf-8",
        newline="\n",
    )
    queried = run_command(
        [
            "bcftools",
            "query",
            "--allow-undef-tags",
            "-f",
            "%POS\t%ALT\t%INFO/END\n",
            str(vcf),
        ],
        capture_output=True,
    ).stdout.strip()
    pos, alt, end = queried.split("\t")
    expected = alt == "." and end.isdecimal() and int(end) >= int(pos)
    assert expected is True
    assert is_gvcf(str(vcf)) is expected


def test_vcf_input_non_format_ninth_column_falls_back_to_bcftools(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """A #CHROM header whose 9th column is not FORMAT must fall back to
    HTSlib/bcftools instead of being accepted by the fast text scanner."""
    from wgsextract_cli.core.utils import ToolExecutionError
    from wgsextract_cli.core.vcf_input import is_gvcf

    bad = tmp_path / "bad_col9.vcf"
    bad.write_text(
        HEADER
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tGT\tSample\n"
        + "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(
        ToolExecutionError, match="FORMAT is missing|could not parse header"
    ):
        is_gvcf(str(bad))
    capfd.readouterr()
    with pytest.raises(ToolExecutionError, match="bcftools failed"):
        is_gvcf(str(bad), header=HEADER)
    assert "FORMAT is missing" in capfd.readouterr().err
