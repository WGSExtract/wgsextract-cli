"""Scientific regressions from PR #1026's review of issue #863."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from tests.ancestry_helpers import NAME, build
from tests.fakes.in_process_cli import (
    _CompletedProcess,
    _deliver_stream,
    install_spawn_hooks,
)
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser, fast_bgzip_index_text
from wgsextract_cli import api
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands.ancestry.admixture import vcf_genotypes
from wgsextract_cli.core import process_registry, utils
from wgsextract_cli.core.ancestry_reference import AncestryReference
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.results import fingerprint
from wgsextract_cli.main import main

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_PYSAM_LOCK = threading.Lock()
_PARSER_LOCK = threading.Lock()
_REAL_BUILD_PARSER = cli_parser.build_parser

FORMATS = (
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
    '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
    '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
)


def _pre_resolved_tool(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_pre_resolved(exe: str, expected: Path | None, *, has_env: bool) -> bool:
    if expected is None:
        return False
    is_abs = os.path.isabs(exe)
    if has_env and not is_abs:
        return False
    if not is_abs and (os.sep in exe or (bool(os.altsep) and os.altsep in exe)):
        return False
    candidate = exe if is_abs else shutil.which(exe)
    if not candidate:
        return False
    try:
        return Path(candidate).resolve() == expected
    except OSError:
        return False


def _run_pysam_htslib(
    cmd: list[str],
    *,
    bcftools_path: Path | None,
    tabix_path: Path | None,
    has_env: bool,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    args = cmd[1:]
    if args == ["--version"]:
        return None

    if _matches_pre_resolved(cmd[0], bcftools_path, has_env=has_env):
        if (len(args) == 3 and args[0] == "view" and args[1] == "-h") or (
            len(args) == 4
            and args[0] == "view"
            and set(args[1:3]) == {"--no-version", "-h"}
        ):
            target = args[-1]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError, NotImplementedError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if len(args) == 3 and args[0] == "query" and args[1] == "-l":
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                    return (0, "\n".join(samples) + "\n" if samples else "", "")
                except (OSError, ValueError, NotImplementedError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if len(args) == 3 and args[0] == "index" and args[1] in ("-s", "--nrecords"):
            target = args[2]
            if (
                target == "-"
                or not Path(target).is_file()
                or not Path(f"{target}.tbi").is_file()
                or Path(f"{target}.csi").is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    if args[1] == "--nrecords":
                        with _pysam.TabixFile(target) as tbx:
                            total = sum(
                                sum(1 for _ in tbx.fetch(chrom))
                                for chrom in tbx.contigs
                            )
                        return (0, f"{total}\n", "")
                    with (
                        _pysam.VariantFile(target) as vf,
                        _pysam.TabixFile(target) as tbx,
                    ):
                        lines: list[str] = []
                        for chrom in tbx.contigs:
                            count = sum(1 for _ in tbx.fetch(chrom))
                            if count <= 0:
                                continue
                            contig = vf.header.contigs.get(chrom)
                            length = (
                                str(contig.length)
                                if contig is not None and contig.length is not None
                                else "."
                            )
                            lines.append(f"{chrom}\t{length}\t{count}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_pre_resolved(cmd[0], tabix_path, has_env=has_env):
        if args in (["-f", "-p", "vcf", args[-1]], ["-p", "vcf", args[-1]]):
            target = args[-1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(target, preset="vcf", force=args[0] == "-f")
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            prev_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate)

    bcftools_path = _pre_resolved_tool("bcftools")
    tabix_path = _pre_resolved_tool("tabix")
    install_spawn_hooks(monkeypatch, in_process_cli=True)

    cached_lazy_parser()

    def _build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=False)
        with _PARSER_LOCK:
            saved = cli_parser.build_parser
            cli_parser.build_parser = _REAL_BUILD_PARSER
            try:
                return cached_lazy_parser()
            finally:
                cli_parser.build_parser = saved

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)

    if _pysam is None or (bcftools_path is None and tabix_path is None):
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
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        has_env = kwargs.get("env") is not None
        if (
            same_cwd
            and stdin in (None, subprocess.DEVNULL)
            and cmd_list
            and not (has_env and not os.path.isabs(cmd_list[0]))
        ):
            result = _run_pysam_htslib(
                cmd_list,
                bcftools_path=bcftools_path,
                tabix_path=tabix_path,
                has_env=has_env,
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
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


def _vcf(path: Path, header: str, rows: list[str], sample: bool = True) -> str:
    content = (
        "##fileformat=VCFv4.2\n"
        + header
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
        + ("\tFORMAT\tS" if sample else "")
        + "\n"
        + "\n".join(rows)
        + "\n"
    )
    return fast_bgzip_index_text(Path(f"{path}.gz"), content)


@pytest.fixture(scope="module")
def _quality_world(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return build(
        tmp_path_factory.mktemp("ancestry_quality_panel"),
        [1, 0, 0, 0, 0, 0, 0],
        contigs=("chr1",),
        sites_per_contig=9,
        length=4000,
    )


@pytest.fixture(scope="module")
def _incompatible_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[dict[str, Any], Path, str]:
    root = tmp_path_factory.mktemp("ancestry_incompat")
    world = build(
        root / "panel",
        [1, 0, 0, 0, 0, 0, 0],
        contigs=("chr1",),
        sites_per_contig=4,
        length=4000,
    )
    rows = []
    for i, (_, pos, ref, alt) in enumerate(world["sites"]):
        # Two anchors spell REF explicitly; two sites are inside blocks.
        start = pos if i < 2 else pos - 1
        base = (alt if i == 1 else ref) if i < 2 else world["seqs"]["chr1"][start - 1]
        rows.append(
            f"chr1\t{start}\t.\t{base}\t<NON_REF>\t.\tPASS\tEND={pos}"
            "\tGT:MIN_DP:GQ\t0/0:30:50"
        )
    # The last panel REF is incompatible with the supplied FASTA.
    panel = world["reflib"] / "ancestry" / NAME
    with np.load(panel) as data:
        arrays = {key: data[key] for key in data.files}
    arrays["ref"][3] = world["sites"][3][3].encode()
    np.savez_compressed(panel, **arrays)
    vcf = _vcf(
        root / "sample.g.vcf",
        "##contig=<ID=chr1,length=4000>\n" + FORMATS,
        rows,
    )
    return world, panel, vcf


@pytest.fixture(scope="module")
def _point_only_world(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return build(
        tmp_path_factory.mktemp("ancestry_point_only_panel"), [1, 0, 0, 0, 0, 0, 0]
    )


@pytest.fixture(scope="module")
def _clinvar_base_ref(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("clinvar_ref")
    return write_fasta(
        root / "reference.fa",
        {"chr1": "C" + "A" * 118 + "CG" * 90 + "C", "chrM": "A" * 16571},
    )


@needs_htslib
@pytest.mark.parametrize("model", ["gq", "depth_only"])
def test_1026_ancestry_quality_floor_does_not_depend_on_genotype(
    tmp_path: Path, _quality_world: dict[str, Any], model: str
) -> None:
    world = _quality_world
    header = "##contig=<ID=1>\n" + FORMATS
    if model == "depth_only":
        from wgsextract_cli.core.reference_evidence import Provenance

        header += Provenance("bcftools", "test", model).header() + "\n"
    rows = []
    for i, (_, pos, ref, alt) in enumerate(world["sites"]):
        depth, gq = [(3, 50), (30, 3), (30, 50)][i // 3]
        gt = ("0/0", "0/1", "1/1")[i % 3]
        rows.append(
            f"1\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT:DP:GQ\t{gt}:{depth}:{gq}"
        )
    vcf = _vcf(tmp_path / "sample.g.vcf", header, rows)
    work = tmp_path / "work"
    work.mkdir()
    genotypes = vcf_genotypes(
        vcf,
        AncestryReference(world["reflib"] / "ancestry" / NAME),
        work,
        build="hg38",
        evidence=vcf,
        reference_fasta=str(world["fasta"]),
    )
    expected = [6, 7, 8] if model == "gq" else [3, 4, 5, 6, 7, 8]
    assert genotypes.rows.tolist() == expected
    assert np.argmax(genotypes.likelihoods, axis=1).tolist() == [
        i % 3 for i in expected
    ]


@needs_htslib
@pytest.mark.parametrize("with_fasta", [True, False])
def test_1026_ancestry_does_not_fill_incompatible_or_unverified_reference(
    tmp_path: Path,
    _incompatible_fixture: tuple[dict[str, Any], Path, str],
    with_fasta: bool,
) -> None:
    world, panel, vcf = _incompatible_fixture
    work = tmp_path / "work"
    work.mkdir()
    genotypes = vcf_genotypes(
        vcf,
        AncestryReference(panel),
        work,
        build="hg38",
        evidence=vcf,
        reference_fasta=str(world["fasta"]) if with_fasta else None,
    )
    assert genotypes.rows.tolist() == ([0, 2] if with_fasta else [0])


@needs_htslib
@pytest.mark.parametrize("marker", ["wgseReferenceEvidence", "GVCFBlock"])
def test_1026_qc_ancestry_recognizes_point_only_gvcf_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _point_only_world: dict[str, Any],
    marker: str,
) -> None:
    from wgsextract_cli.core import ancestry_reference

    world = _point_only_world
    monkeypatch.setattr(ancestry_reference, "SHA256", world["sha256"])
    rows = [
        f"chr{c}\t{pos}\t.\t{ref}\t.\t.\tPASS\t.\tGT:DP:GQ\t0/0:0:50"
        for c, pos, ref, _ in world["sites"]
    ]
    vcf = _vcf(
        tmp_path / "sample.vcf",
        "".join(f"##contig=<ID={c},length=400000>\n" for c in world["contigs"])
        + f"##{marker}=<ID=reference>\n"
        + FORMATS.replace(
            '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n', ""
        ),
        rows,
    )
    result = api.ancestry.admixture(
        api.AncestryAdmixtureParams(
            input=Path(vcf),
            ref=world["fasta"],
            build="hg38",
            bootstrap=0,
            threads=1,
            outdir=tmp_path / "out",
        ),
        check=False,
    )
    assert result.exit_code == 1
    assert "0" in str(result.error) and "sites" in str(result.error)


@needs_htslib
@pytest.mark.parametrize("consumer", ["clinvar", "analyze"])
@pytest.mark.parametrize("evidence_alt", ["A", "A,<NON_REF>"])
def test_1026_clinvar_evidence_uses_normalized_compatible_full_spans(
    tmp_path: Path, _clinvar_base_ref: Path, consumer: str, evidence_alt: str
) -> None:
    """Review: END, repeat left-alignment, incompatible hg19 chrM and
    lengthless evidence headers must not produce false reference claims."""
    ref = tmp_path / "reference.fa"
    shutil.copyfile(_clinvar_base_ref, ref)
    shutil.copyfile(Path(f"{_clinvar_base_ref}.fai"), Path(f"{ref}.fai"))
    calls = _vcf(
        tmp_path / "calls.vcf",
        "##contig=<ID=chr1,length=300>\n" + FORMATS,
        ["chr1\t100\t.\tAA\tA\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50"],
    )
    evidence = _vcf(
        tmp_path / "calls.g.vcf",
        "##contig=<ID=1>\n##contig=<ID=MT>\n" + FORMATS,
        [
            "1\t1\t.\tC\t<NON_REF>\t.\tPASS\tEND=99\tGT:MIN_DP:GQ\t0/0:30:50",
            f"1\t100\t.\tAA\t{evidence_alt}\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:50",
            "1\t150\t.\tC\t<NON_REF>\t.\tPASS\tEND=150\tGT:MIN_DP:GQ\t0/0:30:50",
            "MT\t1\t.\tA\t<NON_REF>\t.\tPASS\tEND=100\tGT:MIN_DP:GQ\t0/0:30:50",
        ],
    )
    (tmp_path / "manifests").mkdir(exist_ok=True)
    (tmp_path / "manifests" / "calls.manifest.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "outputs": [
                    {"path": path, "role": role, "fingerprint": fingerprint(path)}
                    for path, role in [
                        (calls, "variants"),
                        (evidence, "reference_evidence"),
                    ]
                ],
            }
        ),
        encoding="utf-8",
    )
    clinvar = _vcf(
        tmp_path / "clinvar.vcf",
        "##contig=<ID=1,length=300>\n##contig=<ID=MT,length=16569>\n"
        '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="Significance">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n',
        [
            "1\t5\tp\tA\tG\t.\tPASS\tCLNSIG=Pathogenic",
            "1\t90\tdel\tAA\tA\t.\tPASS\tCLNSIG=Pathogenic",
            "1\t150\tsv\tC\t<DEL>\t.\tPASS\tCLNSIG=Pathogenic;END=200",
            "MT\t20\tmito\tA\tG\t.\tPASS\tCLNSIG=Pathogenic",
        ],
        sample=False,
    )
    if consumer == "clinvar":
        result = api.annotate.clinvar(
            api.AnnotateClinvarParams(
                vcf_input=Path(calls),
                clinvar_file=Path(clinvar),
                ref=ref,
                outdir=tmp_path / "out",
                threads=1,
            )
        )
        details = result.details
    else:
        config = tmp_path / "config.toml"
        config.write_text(
            f"clinvar_vcf_path = {json.dumps(clinvar)}\n"
            + state_directory_setting(tmp_path),
            encoding="utf-8",
        )
        main(
            [
                "--config",
                str(config),
                "analyze",
                "comprehensive",
                "--vcf-inputs",
                calls,
                "--ref",
                str(ref),
                "--outdir",
                str(tmp_path / "out"),
                "--threads",
                "1",
            ]
        )
        details = next(
            json.loads(path.read_text(encoding="utf-8"))["details"]
            for path in (tmp_path / "out").rglob("*.manifest.json")
            if "confidence"
            in (json.loads(path.read_text(encoding="utf-8")).get("details") or {})
        )
    checked = details["confidence"][0]["reference_evidence"]["checked"]
    assert checked["clinvar_pathogenic_sites"] == {
        "sites": 3,
        "states": {"callable_reference": 1, "uncovered": 1, "variant": 1},
    }
    assert checked["calls"] == {"sites": 1, "states": {"variant": 1}}
