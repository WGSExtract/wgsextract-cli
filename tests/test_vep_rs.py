"""`annotate vep|download|verify --engine vep-rs` with the real vep-rs and
vep-cache-builder on a one-gene genome (tests/fixtures/vep_rs), skipped when
they aren't installed (`pixi install -e vep-rs`)."""

import argparse
import collections
import csv
import gzip
import json
import shutil
import sys
import threading
from collections.abc import Iterator
from functools import cache
from os import utime
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes.in_process_cli import install_in_process_cli_children
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, needs_tools
from tests.http_server import RangeServer, serving
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import (
    fast_bgzip,
    fast_bgzip_index_text,
    fast_run_wgsextract,
)
from tests.vep_pgs_helpers import (
    atomic_fixture_cache,
    put_vep_rs_on_path,
    run_cli_in_process,
    shared_basetemp_cache,
)
from wgsextract_cli import api
from wgsextract_cli.api import AnnotateVepParams
from wgsextract_cli.api.data import DataCheckParams, DataGetParams, DataRemoveParams
from wgsextract_cli.commands.data_resources import vep_rs_cache as _vep_rs_cache
from wgsextract_cli.commands.data_resources.vep_rs_cache import (
    _CORE_TABLES,
    _VARIATION_TABLES,
    _expected_sums,
)
from wgsextract_cli.core import containers, process_registry, utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError

FIXTURES = Path(__file__).parent / "fixtures" / "vep_rs"
needs_vep_rs = needs_tools("vep-rs", "vep-cache-builder")
pytestmark = needs_htslib

# TINY1 (ENST00000000001) is a two-exon gene on contig 1 at 1001-1300; codon 2
# (ACC, Thr) starts at 1014.
_VCF = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=1,length=3000>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    "1\t1014\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
    "1\t1150\t.\tT\tA\t50\tPASS\t.\tGT\t1/1\n"
)


# Ensembl's variation VCFs for the fixture gene's two sites: the germline
# file names them, the 1000 Genomes file gives their population frequencies.
_ENSEMBL_VCF_HEADER = "".join(
    f'##INFO=<ID={population},Number=A,Type=Float,Description="{population}">\n'
    for population in ("AFR", "AMR", "EAS", "EUR", "SAS")
)
_VARIATION_VCFS = {
    "homo_sapiens-chr1.vcf": "1\t1014\trs100\tA\tG\t.\t.\tTSA=SNV\n"
    "1\t1150\trs200\tT\tA\t.\t.\tTSA=SNV\n",
    "1000GENOMES-phase_3.vcf": "1\t1014\trs100\tA\tG\t.\t.\t"
    "AFR=0.01;AMR=0.02;EAS=0;EUR=0.3;SAS=0.05\n"
    "1\t1150\trs200\tT\tA\t.\t.\tAFR=0.5;AMR=0.4;EAS=0.6;EUR=0.45;SAS=0.5\n",
}


def _variation_inputs(folder: Path) -> list[str]:
    """vep-cache-builder's arguments for the fixture's known variants, read
    from local files as `data get vep` hands them over: no network."""
    from wgsextract_cli.core.utils import run_command

    vcfs, dumps = folder / "vcfs", folder / "dumps"
    vcfs.mkdir(parents=True)
    dumps.mkdir()
    for name, records in _VARIATION_VCFS.items():
        gz = fast_bgzip(
            vcfs / f"{name}.gz",
            "##fileformat=VCFv4.1\n##contig=<ID=1,length=3000>\n"
            '##INFO=<ID=TSA,Number=1,Type=String,Description="TSA">\n'
            + _ENSEMBL_VCF_HEADER
            + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            + records,
        )
        run_command([get_tool_path("bcftools") or "bcftools", "index", gz])
    for table in _VARIATION_TABLES:
        (dumps / f"{table}.txt.gz").write_bytes(gzip.compress(b""))
    return [
        "--include-variations",
        "--variation-vcf-dir", str(vcfs),
        "--variation-dumps", str(dumps),
    ]  # fmt: skip


def _domain_inputs(dumps: Path) -> list[str]:
    dumps.mkdir()
    fixtures = {
        "gene": (
            "100\tprotein_coding\t1\t1\t1001\t1300\t1\t\\N\tensembl_havana\t"
            "\\N\t1\t200\tENSG00000000001\t1\t\\N\t\\N\n"
        ),
        "transcript": (
            "200\t100\t1\t1\t1001\t1300\t1\t\\N\tensembl_havana\t"
            "protein_coding\t\\N\t1\t300\tENST00000000001\t1\t\\N\t\\N\n"
        ),
        "translation": "300\t200\t11\t501\t90\t502\tENSP00000000001\t1\t\\N\t\\N\n",
        "analysis_description": "8633\tProtein features from Pfam\tPfam\t1\t\\N\n",
        "protein_feature": (
            "70001\t300\t1\t3\t1\t3\tPF00102\t8633\t\\N\t\\N\t\\N\t\t\t\t\\N\n"
            "70002\t300\t10\t20\t1\t11\tPF00080\t8633\t\\N\t\\N\t\\N\t\t\t\t\\N\n"
        ),
    }
    # Missing tables make the builder fetch them, even on a fixture genome.
    for table in (*_CORE_TABLES, "phenotype", "phenotype_feature"):
        (dumps / f"{table}.txt.gz").write_bytes(
            gzip.compress(fixtures.get(table, "").encode("ascii"))
        )
    return ["--core-dumps", str(dumps)]


def _build_cache(
    cache_root: Path, *, variations: bool = False, domains: bool = False
) -> Path:
    """A vep-rs cache of the fixture gene, as vep-cache-builder makes it."""
    from wgsextract_cli.core.utils import run_command

    version_dir = cache_root / "vep-rs" / "homo_sapiens" / "116_GRCh38"
    cache_root.mkdir(parents=True)
    genome = cache_root.parent / "genome.fa"
    shutil.copy(FIXTURES / "genome.fa", genome)
    run_command(["samtools", "faidx", str(genome)])
    extra = _variation_inputs(cache_root.parent / "ensembl") if variations else []
    if domains:
        extra += _domain_inputs(cache_root.parent / "core")
    run_command(
        [
            get_tool_path("vep-cache-builder") or "vep-cache-builder",
            "--release", "116", "--assembly", "GRCh38",
            "--gff3", str(FIXTURES / "genes.gff3"),
            "--fasta", str(FIXTURES / "protein.fa"),
            "--genome-fasta", str(genome),
            "--output-dir", str(version_dir),
            *extra,
        ],
        capture_output=True,
    )  # fmt: skip
    return version_dir


def _install_safe_fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable pysam read-only htslib queries without untimed --version probes."""
    orig_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn
    if fast_spawn is not orig_spawn:

        def _guarded_spawn(self, name, cmd, *args, **kwargs):
            cmd_list = [str(part) for part in cmd]
            if len(cmd_list) == 2 and cmd_list[1] == "--version":
                return orig_spawn(self, name, cmd, *args, **kwargs)
            return fast_spawn(self, name, cmd, *args, **kwargs)

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never pass in-process handles (pid <= 0) into OS process-tree cleanup."""
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes):
        real = []
        for proc in processes:
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid <= 0:
                proc.terminate()
            else:
                real.append(proc)
        if real:
            prev_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(containers, "terminate_trees", _safe_terminate)


@pytest.fixture(autouse=True)
def _fast_vep_rs_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_tool_version_cache(monkeypatch)
    _install_safe_fast_htslib_queries(monkeypatch)
    install_in_process_cli_children(monkeypatch)
    _install_safe_terminate(monkeypatch)
    # Keep one API test exercising the real `pixi run -e vep-rs` wrapper path.
    if request.node.name != "test_vep_rs_is_the_default_engine":
        put_vep_rs_on_path(monkeypatch)


def _cached_vep_rs_template(
    tmp_path_factory: pytest.TempPathFactory,
    *,
    variations: bool = False,
    domains: bool = False,
) -> Path:
    variant = f"v{int(variations)}-d{int(domains)}"
    cache_dir = shared_basetemp_cache(tmp_path_factory, "vep-rs-cache") / variant
    with pytest.MonkeyPatch.context() as mp:
        put_vep_rs_on_path(mp)
        builder = get_tool_path("vep-cache-builder") or "vep-cache-builder"
        samtools = get_tool_path("samtools") or "samtools"
        tools: list[str] = [builder, samtools]
        if variations:
            tools.append(get_tool_path("bcftools") or "bcftools")
        return atomic_fixture_cache(
            cache_dir,
            f"vep-rs-template:{variant}".encode(),
            source_files=[
                Path(__file__),
                FIXTURES / "genome.fa",
                FIXTURES / "genes.gff3",
                FIXTURES / "protein.fa",
            ],
            tools=tools,
            names=("cache", "genome.fa", "genome.fa.fai"),
            build=lambda root: _build_cache(
                root / "cache", variations=variations, domains=domains
            ),
        )


@pytest.fixture(scope="module")
def _vep_rs_cache_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _cached_vep_rs_template(tmp_path_factory)


@pytest.fixture(scope="module")
def _vep_rs_domains_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _cached_vep_rs_template(tmp_path_factory, domains=True)


@pytest.fixture(scope="module")
def _vep_rs_variations_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _cached_vep_rs_template(tmp_path_factory, variations=True)


@pytest.fixture
def vep_rs_cache(tmp_path: Path, _vep_rs_cache_template: Path) -> Path:
    shutil.copytree(_vep_rs_cache_template / "cache", tmp_path / "cache")
    shutil.copy2(_vep_rs_cache_template / "genome.fa", tmp_path / "genome.fa")
    shutil.copy2(_vep_rs_cache_template / "genome.fa.fai", tmp_path / "genome.fa.fai")
    return tmp_path / "cache" / "vep-rs" / "homo_sapiens" / "116_GRCh38"


@pytest.fixture(scope="module")
def _shared_input_vcf(tmp_path_factory: pytest.TempPathFactory) -> str:
    root = tmp_path_factory.mktemp("vep-rs-input")
    return fast_bgzip_index_text(root / "in.vcf.gz", _VCF)


@pytest.fixture(scope="module")
def _shared_vep_server() -> Iterator[RangeServer]:
    with serving(data=None) as srv:
        yield srv


@pytest.fixture
def vep_server(_shared_vep_server: RangeServer) -> Iterator[RangeServer]:
    srv = _shared_vep_server
    srv.data = None
    srv.files.clear()
    srv.drops = 0
    srv.drop_paths.clear()
    srv.drop_starts.clear()
    srv.statuses.clear()
    srv.redirects.clear()
    srv.get_errors.clear()
    srv.delays.clear()
    srv.body_pauses.clear()
    srv.body_pause_timeout = 10
    srv.body_disconnects.clear()
    srv.resume_body_paths.clear()
    srv.headers.clear()
    srv.requests.clear()
    srv.raw_requests.clear()
    srv.client_ports.clear()
    srv.get_paths.clear()
    srv.paths.clear()
    try:
        yield srv
    finally:
        for _, _, release in list(srv.body_pauses.values()):
            release.set()
        srv.drain()


def _csq(vcf_gz: str) -> dict[int, dict[str, str]]:
    """Each record's CSQ for TINY1's transcript, by position, read by field
    name from the header as the variant table reads it."""
    fields: list[str] = []
    out = {}
    with gzip.open(vcf_gz, "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("##INFO=<ID=CSQ"):
                fields = line.split("Format: ")[1].split('"')[0].split("|")
            elif not line.startswith("#"):
                cols = line.split("\t")
                csq = next(kv[4:] for kv in cols[7].split(";") if kv.startswith("CSQ="))
                out[int(cols[1])] = dict(
                    zip(fields, csq.split(",")[0].split("|"), strict=True)
                )
    return out


@needs_vep_rs
def test_vep_rs_annotates_and_feeds_the_variant_table(
    tmp_path, _vep_rs_cache_template, _shared_input_vcf
):
    out = tmp_path / "out"

    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(_shared_input_vcf),
            engine="vep-rs",
            vep_cache=_vep_rs_cache_template / "cache",
            ref=_vep_rs_cache_template / "genome.fa",
            outdir=out,
        )
    )

    annotated = str(out / "in_vep.vcf.gz")
    assert result.metrics["engine"] == "vep-rs"
    assert Path(annotated + ".tbi").is_file()
    csq = _csq(annotated)
    assert csq[1014]["Consequence"] == "missense_variant"
    assert csq[1014]["SYMBOL"] == "TINY1"
    assert csq[1014]["HGVSp"] == "ENSP00000000001:p.Thr2Ala"
    assert csq[1150]["Consequence"] == "intron_variant"
    # A builder cache without variations or prediction matrices says so.
    assert "vep_cache_gaps" in {w.code for w in result.warnings}

    table = api.vcf.export(api.VcfExportParams(input=Path(annotated), outdir=out))
    rows = next(o.path for o in table.outputs if o.path.endswith(".tsv"))
    text = Path(rows).read_text(encoding="utf-8")
    assert "TINY1" in text and "missense_variant" in text


@needs_vep_rs
def test_1125_vep_rs_add_chr_matches_already_prefixed_input(
    tmp_path, _vep_rs_cache_template, _shared_input_vcf
):
    prefixed = fast_bgzip_index_text(
        tmp_path / "prefixed.vcf.gz",
        _VCF.replace("ID=1,", "ID=chr1,").replace("\n1\t", "\nchr1\t"),
    )
    bodies = []
    for name, source, add_chr in (
        ("rewrite", _shared_input_vcf, True),
        ("prefixed", prefixed, False),
    ):
        result = api.annotate.vep(
            AnnotateVepParams(
                input=Path(source),
                engine="vep-rs",
                add_chr=add_chr,
                vep_cache=_vep_rs_cache_template / "cache",
                ref=_vep_rs_cache_template / "genome.fa",
                outdir=tmp_path / name,
            )
        )
        annotated = next(o.path for o in result.outputs if o.role == "vep_annotated")
        with gzip.open(annotated, "rt", encoding="utf-8") as stream:
            bodies.append([line for line in stream if not line.startswith("#")])
    assert bodies[0] == bodies[1]
    assert len(bodies[0]) == 2


@needs_vep_rs
def test_1622_exports_residue_overlap_from_native_vep_rs_cache(
    tmp_path: Path, _vep_rs_domains_template: Path, _shared_input_vcf: str
) -> None:
    out = tmp_path / "out"
    api.annotate.vep(
        AnnotateVepParams(
            input=Path(_shared_input_vcf),
            engine="vep-rs",
            vep_cache=_vep_rs_domains_template / "cache",
            ref=_vep_rs_domains_template / "genome.fa",
            outdir=out,
            threads=1,
        )
    )
    table = api.vcf.export(api.VcfExportParams(input=out / "in_vep.vcf.gz", outdir=out))
    tsv = next(o.path for o in table.outputs if o.role == "variant_table")
    with open(tsv, encoding="utf-8", newline="") as stream:
        coding, intronic = csv.DictReader(stream, delimiter="\t")
    assert (coding["protein_position"], coding["protein_position_end"]) == ("2", "2")
    assert coding["domains"] == "Pfam:PF00102"
    assert not intronic["domains"] and not intronic["protein_position"]


@needs_vep_rs
def test_1354_vep_rs_frequencies_are_1000_genomes_never_gnomad(
    tmp_path, _vep_rs_variations_template, _shared_input_vcf
):
    out = tmp_path / "out"

    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(_shared_input_vcf),
            engine="vep-rs",
            vep_cache=_vep_rs_variations_template / "cache",
            ref=_vep_rs_variations_template / "genome.fa",
            outdir=out,
        )
    )

    annotated = str(out / "in_vep.vcf.gz")
    csq = _csq(annotated)
    assert (csq[1014]["AF"], csq[1014]["MAX_AF"]) == ("0.0755", "0.3")
    assert csq[1014]["gnomADg_AF"] == csq[1014]["gnomADe_AF"] == ""
    gaps = next(w for w in result.warnings if w.code == "vep_cache_gaps")
    assert "gnomAD frequencies" in gaps.message and "annotate gnomad" in gaps.message

    table = api.vcf.export(api.VcfExportParams(input=Path(annotated), outdir=out))
    tsv = next(o.path for o in table.outputs if o.path.endswith(".tsv"))
    with open(tsv, encoding="utf-8", newline="") as f:
        rows = {r["pos"]: r for r in csv.DictReader(f, delimiter="\t")}
    assert (rows["1014"]["gnomad_af"], rows["1014"]["kg_af"]) == ("", "0.0755")
    assert (rows["1150"]["kg_af"], rows["1150"]["max_af"]) == ("0.4964", "0.6")
    assert "gnomad_af_missing" in {w.code for w in table.warnings}


@needs_vep_rs
def test_vep_rs_is_the_default_engine(
    tmp_path, _vep_rs_cache_template, _shared_input_vcf, monkeypatch
):
    """#602: with no --engine or vep_engine, annotate vep annotates with vep-rs."""
    from wgsextract_cli.core.config import settings

    monkeypatch.delitem(settings, "vep_engine", raising=False)
    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(_shared_input_vcf),
            vep_cache=_vep_rs_cache_template / "cache",
            ref=_vep_rs_cache_template / "genome.fa",
            outdir=tmp_path / "o",
        )
    )

    assert result.metrics["engine"] == "vep-rs"
    assert _csq(str(tmp_path / "o" / "in_vep.vcf.gz"))[1014]["SYMBOL"] == "TINY1"


@needs_vep_rs
def test_vep_rs_engine_comes_from_config(
    tmp_path, _vep_rs_cache_template, _shared_input_vcf, monkeypatch
):
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "vep_engine", "vep-rs")

    fast_run_wgsextract(
        "annotate", "vep", "-i", _shared_input_vcf, "--vep-cache",
        str(_vep_rs_cache_template / "cache"), "--ref",
        str(_vep_rs_cache_template / "genome.fa"), "-o", str(tmp_path / "o"),
    )  # fmt: skip

    assert _csq(str(tmp_path / "o" / "in_vep.vcf.gz"))[1014]["SYMBOL"] == "TINY1"


@needs_vep_rs
def test_vep_rs_without_its_cache_names_the_download(tmp_path, _shared_input_vcf):
    (tmp_path / "empty").mkdir()

    result = api.annotate.vep(
        AnnotateVepParams(
            input=Path(_shared_input_vcf),
            outdir=tmp_path,
            engine="vep-rs",
            vep_cache=tmp_path / "empty",
            vep_assembly="GRCh38",
        ),
        check=False,
    )

    assert result.status != "ok"
    assert any("data get vep --engine vep-rs" in w.message for w in result.warnings)
    assert not (tmp_path / "in_vep.vcf.gz").exists()


@pytest.mark.parametrize(
    "arg",
    ["--custom file.vcf.gz,X,vcf", "--database", "-CUST file.vcf.gz,X,vcf"],
)
def test_vep_rs_refuses_options_it_would_ignore(tmp_path, _shared_input_vcf, arg):
    with pytest.raises(api.CommandFailed, match="--engine ensembl"):
        api.annotate.vep(
            AnnotateVepParams(
                input=Path(_shared_input_vcf),
                outdir=tmp_path,
                engine="vep-rs",
                vep_args=arg,
            )
        )
    assert not (tmp_path / "in_vep.vcf.gz").exists()


def test_ensembl_vep_is_refused_on_windows_with_the_alternative(tmp_path, monkeypatch):
    from wgsextract_cli.api import _platform_support
    from wgsextract_cli.cli import platform_support

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_platform_support, "assert_native_windows_python", lambda: None)

    def args(engine: str) -> argparse.Namespace:
        return argparse.Namespace(command="annotate", annotate_cmd="vep", engine=engine)

    with pytest.raises(WGSExtractError, match="--engine vep-rs"):
        platform_support.verify_platform_support(args("ensembl"))
    platform_support.verify_platform_support(args("vep-rs"))


@needs_vep_rs
def test_verify_accepts_a_built_cache_and_catches_a_changed_file(
    tmp_path, vep_rs_cache
):
    params = DataCheckParams(
        dataset="vep", engine="vep-rs", vep_cache=vep_rs_cache.parents[2]
    )

    result = api.data.check(params, check=False)
    assert result.status == "ok"
    assert result.metrics["damaged_files"] == 0
    # Only contig 1 is in the fixture: the others are reported missing.
    assert result.metrics["missing_chromosomes"] == 24

    shard = next((vep_rs_cache / "transcripts" / "1").iterdir())
    shard.write_text(
        shard.read_text(encoding="utf-8").replace("TINY1", "TINY2"), encoding="utf-8"
    )
    result = api.data.check(params, check=False)
    assert result.status != "ok"
    assert result.metrics["damaged_files"] == 1


@needs_vep_rs
@pytest.mark.parametrize("manifest", ["", "0" * 64 + "  ../../outside.txt\n"])
def test_verify_fails_on_an_empty_or_escaping_manifest(
    tmp_path, vep_rs_cache, manifest
):
    """Copilot review on #626: a truncated or hostile CHECKSUMS.sha256 must not
    pass as a verified cache."""
    (vep_rs_cache / "CHECKSUMS.sha256").write_text(manifest, encoding="utf-8")

    result = api.data.check(
        DataCheckParams(
            dataset="vep", engine="vep-rs", vep_cache=vep_rs_cache.parents[2]
        ),
        check=False,
    )

    assert result.status != "ok"


# --- data get vep --engine vep-rs ----------------------------------------------
# The Ensembl files download for real (download_file) from a local HTTP
# server; only the mirror table is pointed at it.


def _gz(data: bytes) -> bytes:
    return gzip.compress(data)


@cache
def _ensembl_files_cached() -> tuple[tuple[str, bytes], ...]:
    """The files `data get vep --engine vep-rs --no-variations` fetches, as
    Ensembl lays them out: the fixture gene and genome, and empty tables."""
    from wgsextract_cli.commands.data_resources import vep_rs_cache as rc

    files = {
        "release-116/gff3/homo_sapiens/Homo_sapiens.GRCh38.116.gff3.gz": _gz(
            (FIXTURES / "genes.gff3").read_bytes()
        ),
        "release-116/fasta/homo_sapiens/pep/Homo_sapiens.GRCh38.pep.all.fa.gz": _gz(
            (FIXTURES / "protein.fa").read_bytes()
        ),
        "release-116/fasta/homo_sapiens/dna/"
        "Homo_sapiens.GRCh38.dna.primary_assembly.fa.gz": _gz(
            (FIXTURES / "genome.fa").read_bytes()
        ),
    }
    for table in rc._CORE_TABLES:
        files[f"release-116/mysql/homo_sapiens_core_116_38/{table}.txt.gz"] = _gz(b"")
    for table in ("phenotype", "phenotype_feature"):
        files[f"release-116/mysql/homo_sapiens_variation_116_38/{table}.txt.gz"] = _gz(
            b""
        )
    return tuple(_with_checksums(files).items())


def _ensembl_files() -> dict[str, bytes]:
    return dict(_ensembl_files_cached())


def _bsd_sum_bytes(data: bytes) -> tuple[int, int]:
    checksum = 0
    for byte in data:
        checksum = (((checksum >> 1) | ((checksum & 1) << 15)) + byte) & 0xFFFF
    return checksum, -(-len(data) // 1024)


def _with_checksums(files: dict[str, bytes]) -> dict[str, bytes]:
    """Add each folder's CHECKSUMS, with the BSD sums Ensembl lists."""
    listings: dict[str, list[str]] = collections.defaultdict(list)
    for path, data in files.items():
        folder, name = path.rsplit("/", 1)
        total, blocks = _bsd_sum_bytes(data)
        listings[folder].append(f"{total:05d} {blocks} {name}")
    for folder, lines in listings.items():
        files[f"{folder}/CHECKSUMS"] = ("\n".join(lines) + "\n").encode()
    return files


@needs_vep_rs
@pytest.mark.parametrize("offline_resume_1591", [False, True])
def test_download_builds_the_vep_rs_cache_from_ensembl_files(
    tmp_path, monkeypatch, vep_server, offline_resume_1591
):
    from tests.disk_volumes import Volumes
    from wgsextract_cli.commands.data_resources import vep as vr

    # Room for a real build, whatever the test machine has.
    Volumes(monkeypatch).free[tmp_path] = 100
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    files = _ensembl_files()
    if offline_resume_1591:
        work = tmp_path / "c/vep-rs/.download-homo_sapiens-116_GRCh38"
        for name, data in files.items():
            if name.endswith("/CHECKSUMS"):
                continue
            folder = work / "core_dumps" if "/mysql/" in name else work
            folder.mkdir(parents=True, exist_ok=True)
            dest = folder / Path(name).name
            dest.write_bytes(data)
            Path(f"{dest}.ok").touch()
    vep_server.files.update(files)
    for mirror in vr.VEP_MIRRORS:
        monkeypatch.setitem(vr.VEP_MIRRORS, mirror, vep_server.base)
    result = api.data.get(
        DataGetParams(
            dataset="vep",
            engine="vep-rs",
            vep_cache=tmp_path / "c",
            variations=False,
            network="off" if offline_resume_1591 else None,
        )
    )
    if offline_resume_1591:
        assert not vep_server.requests

    version_dir = tmp_path / "c" / "vep-rs" / "homo_sapiens" / "116_GRCh38"
    assert [o.path for o in result.outputs] == [str(version_dir)]
    assert (version_dir / "transcripts" / "1").is_dir()
    # The downloads are gone once the cache is built.
    assert sorted(p.name for p in (tmp_path / "c" / "vep-rs").iterdir()) == [
        "homo_sapiens"
    ]
    verified = api.data.check(
        DataCheckParams(dataset="vep", engine="vep-rs", vep_cache=tmp_path / "c"),
        check=False,
    )
    assert verified.metrics["damaged_files"] == 0


def _multicontig_inputs(tmp_path: Path) -> dict[str, Path]:
    inputs = {
        "gff3": tmp_path / "genes.gff3.gz",
        "pep": tmp_path / "protein.fa.gz",
        "genome": tmp_path / "genome.fa.gz",
        "core": tmp_path / "core",
        "vcfs": tmp_path / "ensembl/vcfs",
        "variation": tmp_path / "ensembl/dumps",
    }
    _variation_inputs(tmp_path / "ensembl")
    _domain_inputs(inputs["core"])
    gene = (FIXTURES / "genes.gff3").read_text()
    genome = (FIXTURES / "genome.fa").read_text()
    protein = (FIXTURES / "protein.fa").read_text()
    with (
        gzip.open(inputs["gff3"], "wt") as genes,
        gzip.open(inputs["genome"], "wt") as dna,
        gzip.open(inputs["pep"], "wt") as pep,
    ):
        for i, contig in enumerate(("1", "MT", "20", "KI270728.1"), 1):
            records = gene.replace("\n1\t", f"\n{contig}\t")
            genes.write(records.replace("00001", f"{i:05}"))
            dna.write(genome.replace(">1", f">{contig}"))
            pep.write(protein.replace("00001", f"{i:05}"))
    return inputs


@needs_vep_rs
def test_3041_low_memory_build_matches_stock_cache(tmp_path, monkeypatch):
    """Keep every contig, transcript, known variant and builder checksum."""
    from tests.disk_volumes import Volumes
    from wgsextract_cli.core import resource_estimates

    Volumes(monkeypatch).free[tmp_path] = 100
    inputs = _multicontig_inputs(tmp_path)
    monkeypatch.setattr(
        resource_estimates.alignment_memory,
        "windows_commit_limits",
        lambda: resource_estimates.alignment_memory.WindowsCommitLimits(None),
    )
    monkeypatch.setattr(
        _vep_rs_cache, "vep_rs_sources", lambda root, **kwargs: (inputs, [])
    )
    run = _vep_rs_cache.run_command
    builds = []

    def record(cmd):
        if "--gff3" in cmd:
            builds.append(cmd)
        return run(cmd)

    monkeypatch.setattr(_vep_rs_cache, "run_command", record)

    def build(gib):
        builds.clear()
        monkeypatch.setattr(
            resource_estimates.alignment_memory,
            "available_memory",
            lambda: gib * resource_estimates.GIB,
        )
        params = DataGetParams(
            dataset="vep", engine="vep-rs", vep_cache=tmp_path / str(gib), network="off"
        )
        api.data.get(params)
        return params.version_dir()

    stock = build(16)
    assert len(builds) == 1
    bounded = build(8)
    assert len(builds) > 1
    assert (bounded / "CHECKSUMS.sha256").read_bytes() == (
        stock / "CHECKSUMS.sha256"
    ).read_bytes()
    assert not _vep_rs_cache._checksum_failures(bounded)

    # A bad variation file fails after transcript generation, before publication.
    (inputs["vcfs"] / "homo_sapiens-chr1.vcf.gz").write_bytes(b"not a VCF")
    result = api.data.get(
        DataGetParams(
            dataset="vep", engine="vep-rs", vep_cache=tmp_path / "8", network="off"
        ),
        check=False,
    )
    assert result.status != "ok"
    assert (bounded / "CHECKSUMS.sha256").read_bytes() == (
        stock / "CHECKSUMS.sha256"
    ).read_bytes()
    assert not _vep_rs_cache._checksum_failures(bounded)


@needs_vep_rs
def test_download_fails_when_ensembl_checksums_are_unreadable(
    tmp_path, monkeypatch, vep_server
):
    """Copilot review on #626: without the listing a missing file can't be
    told from a lost one, so nothing is built."""
    from wgsextract_cli.commands.data_resources import vep as vr

    vep_server.files.update(
        {k: v for k, v in _ensembl_files().items() if not k.endswith("CHECKSUMS")}
    )
    for mirror in vr.VEP_MIRRORS:
        monkeypatch.setitem(vr.VEP_MIRRORS, mirror, vep_server.base)
    result = api.data.get(
        DataGetParams(
            dataset="vep", engine="vep-rs", vep_cache=tmp_path / "c", variations=False
        ),
        check=False,
    )

    assert result.status != "ok"
    assert not (tmp_path / "c" / "vep-rs" / "homo_sapiens").exists()


@pytest.fixture
def instant_checksum_retries(monkeypatch):
    monkeypatch.setattr(_vep_rs_cache, "CHECKSUM_RETRY_DELAY_SECONDS", 0.0)


@pytest.mark.usefixtures("instant_checksum_retries")
def test_1210_checksum_listing_retries_transient_server_error(vep_server):
    vep_server.files["CHECKSUMS"] = b"42 1 file.gz\n"
    vep_server.get_errors["CHECKSUMS"] = [503]

    assert _expected_sums(vep_server.url_for("CHECKSUMS"), {}) == {"file.gz": (42, 1)}


@pytest.mark.usefixtures("instant_checksum_retries")
@pytest.mark.parametrize(("status", "requests"), [(404, 1), (429, 3)])
def test_1210_checksum_listing_does_not_retry_indefinitely(
    vep_server, status, requests
):
    vep_server.data = b""
    vep_server.statuses["CHECKSUMS"] = status

    with pytest.raises(WGSExtractError, match=f"HTTP {status}"):
        _expected_sums(vep_server.url_for("CHECKSUMS"), {})

    assert len(vep_server.get_paths) == requests


def test_delete_removes_an_unfinished_vep_rs_download(tmp_path):
    work = tmp_path / "vep-rs" / ".download-homo_sapiens-116_GRCh38"
    (work / "core_dumps").mkdir(parents=True)
    (work / "core_dumps" / "gene.txt.gz.partial").write_bytes(b"x")

    api.data.remove(
        DataRemoveParams(dataset="vep", engine="vep-rs", vep_cache=tmp_path)
    )

    assert not work.exists()


@needs_vep_rs
def test_chain_annotate_runs_vep_with_the_configured_vep_rs(
    _vep_rs_cache_template, monkeypatch
):
    """Copilot review on #626: with vep_engine = "vep-rs" and only vep-rs's
    cache, chain-annotate's VEP step isn't skipped as missing Ensembl VEP."""
    from types import SimpleNamespace

    from wgsextract_cli.commands.annotate import chain
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "vep_engine", "vep-rs")
    lib = SimpleNamespace(vep_cache=str(_vep_rs_cache_template / "cache"))

    assert chain.skip_reason("vep", lib) is None  # type: ignore[arg-type]
    monkeypatch.setitem(settings, "vep_engine", "ensembl")
    if get_tool_path("vep") is None:
        assert "vep is not installed" in chain.skip_reason("vep", lib)  # type: ignore[arg-type]


@needs_vep_rs
def test_1291_chain_journals_and_reruns_when_its_vep_cache_changes(
    tmp_path: Path, vep_rs_cache: Path, _shared_input_vcf: str
) -> None:
    from tests.smoke_utils import state_directory_setting

    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"vep_cache_directory = {json.dumps(str(vep_rs_cache.parents[2]))}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    args = [
        "--json", "--config", str(config), "--ref", str(tmp_path / "genome.fa"),
        "annotate", "chain", "--input", _shared_input_vcf, "--outdir", str(out),
        "--annotations", "vep", "--region", "1:1014", "--keep-intermediates",
        "--threads", "1",
    ]  # fmt: skip
    for expected in ("run", "skip", "run"):
        if expected == "run" and out.is_dir():
            info = vep_rs_cache / "info.json"
            saved = info.stat()
            utime(info, ns=(saved.st_atime_ns, saved.st_mtime_ns - 1_000_000_000))
        code, stdout, stderr = run_cli_in_process(args)
        assert code == 0, (stdout, stderr)
        steps = json.loads(stdout)["details"]["steps"]
        assert (
            next(row["action"] for row in steps if row["step"] == "vep:1") == expected
        )
        final = str(out / "chain_annotated.vcf.gz")
        assert {pos: row["Consequence"] for pos, row in _csq(final).items()} == {
            1014: "missense_variant"
        }


@needs_vep_rs
def test_download_refuses_a_cache_folder_without_room_for_the_build(
    tmp_path, monkeypatch, vep_server
):
    """#626 review: the vep-rs build downloads ~17 GB and keeps it until the
    cache is complete, so a folder without room is refused before any
    download."""
    from tests.disk_volumes import Volumes
    from wgsextract_cli.commands.data_resources import vep as vr

    volumes = Volumes(monkeypatch)
    volumes.free[tmp_path] = 5
    vep_server.files.update(_ensembl_files())
    for mirror in vr.VEP_MIRRORS:
        monkeypatch.setitem(vr.VEP_MIRRORS, mirror, vep_server.base)
    result = api.data.get(
        DataGetParams(dataset="vep", engine="vep-rs", vep_cache=tmp_path / "c"),
        check=False,
    )

    assert result.status != "ok"
    assert "GiB free" in (str(result.error) or "")
    assert vep_server.paths == []


@needs_vep_rs
def test_a_failed_download_is_reported_not_the_ones_it_stopped(
    tmp_path, monkeypatch, vep_server
):
    """#626 review: when a later file fails its checksum, the downloads it
    stops must not be reported in its place."""
    from tests.disk_volumes import Volumes
    from wgsextract_cli.commands.data_resources import vep as vr

    Volumes(monkeypatch).free[tmp_path] = 100
    files = _ensembl_files()
    bad = "release-116/mysql/homo_sapiens_variation_116_38/phenotype_feature.txt.gz"
    files[bad] = _gz(b"not what CHECKSUMS lists")
    gff3 = "release-116/gff3/homo_sapiens/Homo_sapiens.GRCh38.116.gff3.gz"
    gff3_started = threading.Event()
    gff3_release = threading.Event()
    gff3_disconnected = threading.Event()
    bad_started = threading.Event()
    vep_server.files.update(files)
    # Pause gff3 before headers, gate the bad file's response on gff3_started
    # so gff3 is definitely active when checksum verification fails, and observe
    # cancellation disconnecting the paused gff3 client.
    vep_server.body_pause_timeout = 10
    vep_server.body_pauses[gff3] = (None, gff3_started, gff3_release)
    vep_server.body_disconnects[gff3] = gff3_disconnected
    vep_server.body_pauses[bad] = (0, bad_started, gff3_started)
    vep_server.resume_body_paths.add(bad)
    for mirror in vr.VEP_MIRRORS:
        monkeypatch.setitem(vr.VEP_MIRRORS, mirror, vep_server.base)
    gff3_was_active = False
    try:
        result = api.data.get(
            DataGetParams(
                dataset="vep",
                engine="vep-rs",
                vep_cache=tmp_path / "c",
                variations=False,
            ),
            check=False,
        )
        gff3_was_active = gff3_started.is_set()
        assert gff3_was_active
        assert gff3_disconnected.wait(timeout=5)
    finally:
        gff3_started.set()
        gff3_release.set()

    assert result.status != "ok"
    assert "phenotype_feature.txt.gz failed its checksum" in str(result.error)
    assert "gff3" not in str(result.error)


# --- T2T-CHM13v2.0 (#630) ---------------------------------------------------
# Ensembl publishes CHM13's gene set as a rapid release, each folder with an
# md5sum.txt; the fixture gene stands in for it, on contig 1.

_CHM13 = "T2T-CHM13v2.0"
_RR = "rapid-release/species/Homo_sapiens/GCA_009914755.4/ensembl"
_GTF = (
    '1\tensembl\ttranscript\t1001\t1300\t.\t+\t.\tgene_id "ENSG00000000001"; '
    'transcript_id "ENST00000000001";\n'
)


@cache
def _chm13_base_files() -> tuple[tuple[str, bytes], ...]:
    stem = "Homo_sapiens-GCA_009914755.4"
    return (
        (
            f"{_RR}/geneset/2022_07/{stem}-2022_07-genes.gff3.gz",
            _gz((FIXTURES / "genes.gff3").read_bytes()),
        ),
        (
            f"{_RR}/geneset/2022_07/{stem}-2022_07-genes.gtf.gz",
            _gz(_GTF.encode()),
        ),
        (
            f"{_RR}/geneset/2022_07/{stem}-2022_07-pep.fa.gz",
            _gz((FIXTURES / "protein.fa").read_bytes()),
        ),
        (
            f"{_RR}/genome/{stem}-unmasked.fa.gz",
            _gz((FIXTURES / "genome.fa").read_bytes()),
        ),
    )


def _chm13_files(**override: bytes) -> dict[str, bytes]:
    import hashlib

    files = dict(_chm13_base_files())
    listings: dict[str, str] = {}
    for path, data in files.items():
        folder, name = path.rsplit("/", 1)
        listings[folder] = listings.get(folder, "") + (
            f"{hashlib.md5(data, usedforsecurity=False).hexdigest()}  {name}\n"
        )
    for path, data in override.items():
        files[next(p for p in files if p.endswith(path))] = data
    files |= {f"{f}/md5sum.txt": text.encode() for f, text in listings.items()}
    return files


def _download_chm13(tmp_path, monkeypatch, vep_server, files):
    from tests.disk_volumes import Volumes
    from wgsextract_cli.commands.data_resources import vep as vr

    Volumes(monkeypatch).free[tmp_path] = 100
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    vep_server.files.update(files)
    for mirror in vr.VEP_MIRRORS:
        monkeypatch.setitem(vr.VEP_MIRRORS, mirror, vep_server.base)
    return api.data.get(
        DataGetParams(dataset="vep", assembly=_CHM13, vep_cache=tmp_path / "c"),
        check=False,
    )


@needs_vep_rs
def test_download_builds_a_chm13_cache_that_vep_run_annotates_with(
    tmp_path, monkeypatch, vep_server
):
    """#630: `data get vep --assembly T2T-CHM13v2.0` builds vep-rs's cache from
    Ensembl's CHM13 gene set, and `annotate vep` on a CHM13 VCF uses it."""
    result = _download_chm13(tmp_path, monkeypatch, vep_server, _chm13_files())

    assert result.status == "ok"
    version_dir = tmp_path / "c" / "vep-rs" / "homo_sapiens" / f"116_{_CHM13}"
    assert [o.path for o in result.outputs] == [str(version_dir)]
    # Ensembl has no CHM13 known variants to build from.
    assert "vep_variations_unavailable" in {w.code for w in result.warnings}
    verified = api.data.check(
        DataCheckParams(dataset="vep", assembly=_CHM13, vep_cache=tmp_path / "c"),
        check=False,
    )
    assert verified.status == "ok"

    # A CHM13 VCF, known by its chr1 length: no --assembly needed.
    vcf = fast_bgzip_index_text(
        tmp_path / "chm13.vcf.gz",
        _VCF.replace("length=3000", "length=248387328"),
    )
    run = api.annotate.vep(AnnotateVepParams(input=Path(vcf), vep_cache=tmp_path / "c"))

    assert run.metrics["engine"] == "vep-rs"
    annotated = next(o.path for o in run.outputs if o.role == "vep_annotated")
    csq = _csq(annotated)
    assert csq[1014]["Consequence"] == "missense_variant"
    assert csq[1014]["SYMBOL"] == "TINY1"


@needs_vep_rs
def test_a_chm13_download_failing_its_md5_builds_nothing(
    tmp_path, monkeypatch, vep_server
):
    files = _chm13_files(**{"pep.fa.gz": _gz(b">changed\nM\n")})

    result = _download_chm13(tmp_path, monkeypatch, vep_server, files)

    assert result.status != "ok"
    assert "pep.fa.gz failed its checksum" in str(result.error)
    assert not (tmp_path / "c" / "vep-rs" / "homo_sapiens").exists()


@pytest.mark.parametrize("command", ["run", "download"])
def test_ensembl_vep_is_refused_for_chm13_naming_vep_rs(
    tmp_path, _shared_input_vcf, command
):
    """#630: Ensembl VEP has no CHM13 cache; vep-rs has."""
    if command == "run":
        result = api.annotate.vep(
            AnnotateVepParams(
                input=Path(_shared_input_vcf),
                outdir=tmp_path,
                engine="ensembl",
                vep_assembly=_CHM13,
            ),
            check=False,
        )
    else:
        result = api.data.get(
            DataGetParams(
                dataset="vep",
                engine="ensembl",
                assembly=_CHM13,
                vep_cache=tmp_path / "c",
            ),
            check=False,
        )

    assert result.status != "ok"
    assert "--engine vep-rs" in str(result.error)
    assert not (tmp_path / "c").exists()


@pytest.mark.parametrize("order", [("ensembl", "vep-rs"), ("vep-rs", "ensembl")])
def test_run_wgsextract_reads_vep_engine_from_current_config(
    tmp_path, monkeypatch, order
):
    """Changing settings['vep_engine'] across calls in the same worker must not
    reuse parser defaults captured by an earlier run_wgsextract() invocation."""
    from wgsextract_cli.commands.annotate import vep as vep_cmd
    from wgsextract_cli.core.config import settings

    seen: list[str | None] = []
    monkeypatch.setattr(vep_cmd, "run_vep", lambda params: seen.append(params.engine))

    for engine in order:
        monkeypatch.setitem(settings, "vep_engine", engine)
        run_wgsextract("annotate", "vep", "-i", str(tmp_path / "in.vcf.gz"))

    monkeypatch.delitem(settings, "vep_engine", raising=False)
    run_wgsextract("annotate", "vep", "-i", str(tmp_path / "in.vcf.gz"))

    assert seen == [*order, None]


@pytest.mark.parametrize("document", ["[]", "null", "42", '"cache"'])
def test_verify_vep_rs_cache_rejects_nonobject_metadata(tmp_path, document):
    params = DataCheckParams(dataset="vep", engine="vep-rs", vep_cache=tmp_path)
    folder = params.version_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "info.json").write_text(document)
    with pytest.raises(WGSExtractError, match="info.json.*object"):
        _vep_rs_cache.verify_vep_rs_cache(params)
