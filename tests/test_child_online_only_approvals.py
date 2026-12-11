"""Server and pipeline approvals at real CLI subprocess boundaries (#2581)."""

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.test_online_only_approvals import _offline
from tests.test_vcf_annotations import _query, _sample, _tsv
from wgsextract_cli.api import use_config
from wgsextract_cli.api.vcf_specs.annotations import VcfChainAnnotateParams
from wgsextract_cli.commands._analyze_types import AnalyzeJob
from wgsextract_cli.commands._analyze_workflows import run_cli_subcommand
from wgsextract_cli.commands.benchmark.execution import _run_cli_step
from wgsextract_cli.commands.vcf.chain import run_chain_annotate
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.benchmark_models import BenchmarkJob
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.server.job_paths import online_only_input_paths
from wgsextract_cli.server.online_only_approval import (
    online_only_digest,
    require_online_only_approval,
)

pytestmark = needs_htslib


@pytest.fixture
def child_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Path, bool], None]:
    """Simulate the same placeholder in the parent and in its fresh CLI children."""
    startup = tmp_path / "startup"
    startup.mkdir()
    root = Path(__file__).resolve().parents[1]
    search = [str(startup), str(root)]
    if existing := os.environ.get("PYTHONPATH"):
        search.append(existing)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(search))

    def mark(path: Path, approved: bool) -> None:
        _offline(monkeypatch, path)
        (startup / "sitecustomize.py").write_text(
            "import sys\n"
            'if sys.orig_argv[1:3] == ["-m", "wgsextract_cli.main"]:\n'
            "    from pathlib import Path\n"
            "    from pytest import MonkeyPatch\n"
            "    from tests.test_online_only_approvals import _offline\n"
            "    from tests.test_online_only_files import _forbid_reads\n"
            f"    file = Path({str(path)!r})\n"
            "    patch = MonkeyPatch()\n"
            "    _offline(patch, file)\n"
            f"    if not {approved!r}:\n"
            "        _forbid_reads(patch, {file})\n",
            encoding="utf-8",
        )

    return mark


def _server_approvals(*files: Path) -> frozenset[str]:
    return require_online_only_approval(
        files, allow_online_only=True, digest=online_only_digest(files)
    )


@pytest.fixture
def cadd_inputs(tmp_path: Path) -> tuple[Path, Path, str, Path]:
    library = tmp_path / "library"
    library.mkdir()
    sample = _sample(tmp_path, ["100 snv C T . PASS . GT 0/1"], length=500)
    fasta = write_fasta(
        Path(sample).with_name("hg38.fa"), {"chr1": "A" * 99 + "C" + "A" * 400}
    )
    snv = library / "cadd_hg38.tsv.gz"
    _tsv(snv, "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED", ["1 100 C T 2.5 24.1"])
    return library, fasta, sample, snv


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "undisclosed"])
def test_2581_server_chain_cadd_uses_only_admitted_online_only_approvals(
    cadd_inputs: tuple[Path, Path, str, Path],
    child_placeholder: Callable[[Path, bool], None],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    approved: bool,
) -> None:
    library, fasta, sample, snv = cadd_inputs
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f'reference_library = "{library.as_posix()}"\n',
        encoding="utf-8",
    )
    use_config(config)
    indel = fasta.with_name("cadd_indel_hg38.tsv.gz")
    if not approved:
        _tsv(indel, "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED", ["1 400 AA A 4.2 31"])
        # The parent selects the FASTA but not the track beside it. Passing the
        # resolved FASTA as --ref lets standalone CADD discover that track.
        resolved = ReferenceLibrary(library, input_path=sample)
        assert resolved.fasta == str(fasta)
        assert resolved.cadd_indel_file is None
        assert ReferenceLibrary(fasta, input_path=sample).cadd_indel_file == str(indel)
    child_placeholder(snv if approved else indel, approved)
    outdir = tmp_path / "out"
    params = VcfChainAnnotateParams(
        input=Path(sample), outdir=outdir, ref=library, annotations="cadd"
    )
    files = online_only_input_paths(
        "vcf/chain-annotate", params, params.to_dict(), None
    )
    assert files == ((snv,) if approved else ())
    final = outdir / "chain_annotated.vcf.gz"
    with execution_context.bound(
        server_job=True, approved_online_only=_server_approvals(*files)
    ):
        if approved:
            run_chain_annotate(params)
            assert _query(final, "%ID:%CADD_PHRED\n") == ["snv:24.1"]
        else:
            with pytest.raises(WGSExtractError, match="Annotation step 'cadd' failed"):
                run_chain_annotate(params)
            assert indel.name in caplog.text
            assert "--allow-online-only PATH" in caplog.text
            assert not final.exists()


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "refused"])
def test_2581_analyze_child_requires_parent_approval_for_online_only_track(
    cadd_inputs: tuple[Path, Path, str, Path],
    child_placeholder: Callable[[Path, bool], None],
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    approved: bool,
) -> None:
    library, _, sample, snv = cadd_inputs
    child_placeholder(snv, approved)
    outdir = tmp_path / "out"
    final = outdir / "chain_annotated.vcf.gz"
    job = AnalyzeJob(ref=str(library), threads=1)
    command = [
        "vcf",
        "chain-annotate",
        "--input",
        sample,
        "--outdir",
        str(outdir),
        "--annotations",
        "cadd",
    ]
    with execution_context.bound(
        server_job=True,
        approved_online_only=_server_approvals(snv) if approved else frozenset(),
    ):
        if approved:
            run_cli_subcommand(command, job)
            assert _query(final, "%ID:%CADD_PHRED\n") == ["snv:24.1"]
        else:
            with pytest.raises(WGSExtractError, match="Subcommand failed"):
                run_cli_subcommand(command, job)
            error = capfd.readouterr().err
            assert snv.name in error
            assert "--allow-online-only PATH" in error
            assert not final.exists()


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "refused"])
def test_2581_benchmark_child_requires_parent_approval_for_online_only_fasta(
    child_placeholder: Callable[[Path, bool], None], tmp_path: Path, approved: bool
) -> None:
    fasta = tmp_path / "hg38.fa"
    fasta.write_text(">chr1\nAAAA\n", encoding="utf-8")
    child_placeholder(fasta, approved)
    index = fasta.with_suffix(".fa.fai")
    with execution_context.bound(
        cli_run=True,
        approved_online_only=_server_approvals(fasta) if approved else frozenset(),
    ):
        result = _run_cli_step(
            BenchmarkJob(threads=1),
            "Index",
            "index",
            ["ref", "index", "--ref", str(fasta)],
            tmp_path,
            tmp_path / "logs",
            [index],
        )
    assert result.stderr_log is not None
    error = Path(result.stderr_log).read_text(encoding="utf-8")
    if approved:
        assert result.status == "PASS", error
        assert index.read_text(encoding="utf-8").split()[:2] == ["chr1", "4"]
    else:
        assert result.status == "FAIL"
        assert fasta.name in error
        assert "--allow-online-only PATH" in error
        assert not index.exists()
