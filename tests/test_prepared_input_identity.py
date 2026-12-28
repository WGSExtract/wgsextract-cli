"""Prepared inputs must not become persistent output or resource identities."""

import errno
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from tests.cli_result import wgsextract_result
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.home_isolation import isolate_home
from tests.htslib_helpers import needs_tools, write_fasta
from tests.test_pharmcat import SNPS, _release, _view
from tests.test_pharmcat import _vcf as pharmcat_vcf
from tests.test_pharmcat import pharmcat_env as pharmcat_env
from tests.test_temp_directory import (
    _files_seen_under,
    _python_writes,
    _tree,
)
from tests.test_trio_vcfs import _vcf
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands.annotate.annotation_helpers import prepare_tabix_annotation
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = needs_tools("bcftools", "bgzip", "tabix", "samtools")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None


def _install_safe_terminate_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    real_registry_terminate = process_registry.terminate_trees
    real_utils_terminate = core_utils.terminate_trees

    def _real_processes(processes: Sequence[Any]) -> list[Any]:
        return [
            proc
            for proc in processes
            if isinstance(pid := getattr(proc, "pid", None), int) and pid > 0
        ]

    def _safe_registry_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_registry_terminate(real)

    def _safe_utils_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_utils_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_registry_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_utils_terminate)


@pytest.fixture(autouse=True)
def _fast_prepared_input_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate_trees(monkeypatch)
    install_tool_version_cache(monkeypatch)
    install_cached_build_parser(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


@pytest.fixture(scope="session")
def _prepared_assets(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "prepared-input-identity")
    ready = cache_dir / "assets"
    sentinel = ready / ".complete"
    if sentinel.is_file():
        return ready
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(cache_dir / "assets.lock")):
        if not sentinel.is_file():
            staging = cache_dir / f"assets.{os.getpid()}.staging"
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir(parents=True)
            write_fasta(staging / "ref_1k.fa", {"chr1": "A" * 1000})
            write_fasta(staging / "ref_100k.fa", {"chr1": "T" * 100_000})
            trio_dir = staging / "trio"
            trio_dir.mkdir()
            child = Path(_vcf(trio_dir / "child.vcf.gz", ["500 dn T A 0/1:50"]))
            with gzip.open(child, "rb") as stream:
                (trio_dir / "child.vcf").write_bytes(stream.read())
            child.unlink()
            Path(f"{child}.tbi").unlink()
            _vcf(
                trio_dir / "mother.vcf.gz",
                ["100 . T <*> 0/0:40|END=1000"],
                header='##ALT=<ID=*,Description="Any other allele">\n',
            )
            _vcf(trio_dir / "father.vcf.gz", ["500 . T . 0/0:50"])
            (staging / ".complete").write_text("ok", encoding="utf-8")
            if ready.exists():
                shutil.rmtree(ready)
            staging.rename(ready)
    return ready


def _copy_fasta(template_dir: Path, name: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(template_dir / name, dest)
    shutil.copy2(template_dir / f"{name}.fai", Path(f"{dest}.fai"))
    return dest


def _query_ids(vcf_path: Path) -> list[str]:
    if _pysam is not None:
        with _pysam.VariantFile(str(vcf_path)) as vf:
            return [rec.id or "." for rec in vf]
    return run_command(
        ["bcftools", "query", "-f", "%ID\n", str(vcf_path)], capture_output=True
    ).stdout.split()


def _query_id_and_gts(vcf_path: Path) -> list[str]:
    if _pysam is not None:
        tokens: list[str] = []
        with _pysam.VariantFile(str(vcf_path)) as vf:
            for rec in vf:
                tokens.append(rec.id or ".")
                for sample in rec.samples.values():
                    gt = sample.get("GT")
                    sep = "|" if sample.phased else "/"
                    tokens.append(
                        sep.join("." if a is None else str(a) for a in gt)
                        if gt
                        else "."
                    )
        return tokens
    return run_command(
        ["bcftools", "query", "-f", "%ID[ %GT]\n", str(vcf_path)],
        capture_output=True,
    ).stdout.split()


def _query_gnomad_af(vcf_path: Path, chrom: str, pos: int) -> str:
    if _pysam is not None:
        with _pysam.VariantFile(str(vcf_path)) as vf:
            values: list[str] = []
            for rec in vf.fetch(chrom, pos - 1, pos):
                af = rec.info.get("GNOMAD_AF")
                if isinstance(af, tuple):
                    values.append(
                        ",".join("." if v is None else f"{v:g}" for v in af)
                        if af
                        else "."
                    )
                elif af is None:
                    values.append(".")
                else:
                    values.append(f"{af:g}")
            return "\n".join(values)
    return run_command(
        [
            "bcftools",
            "query",
            "-r",
            f"{chrom}:{pos}-{pos}",
            "-f",
            "%GNOMAD_AF\n",
            str(vcf_path),
        ],
        capture_output=True,
    ).stdout.strip()


@pytest.mark.parametrize("literal_exists", [False, True])
def test_1093_api_annotation_expands_tilde_before_creating_input_scratch(
    tmp_path, monkeypatch, _prepared_assets, literal_exists
):
    home = tmp_path / "home"
    home.mkdir()
    isolate_home(monkeypatch, home)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delitem(settings, "temp_directory", raising=False)
    literal = (tmp_path / "~" / "out").resolve()
    if literal_exists:
        literal.mkdir(parents=True)
    source = _plain_vcf(tmp_path / "lab" / "sample.vcf")
    resource = _plain_vcf(tmp_path / "resources" / "gnomad.vcf", frequency=True)
    ref = _copy_fasta(_prepared_assets, "ref_1k.fa", tmp_path / "ref.fa")
    with _python_writes(monkeypatch) as written:
        result = api.annotate.gnomad(
            api.AnnotateGnomadParams(
                vcf_input=source, gnomad_file=resource, ref=ref, outdir=Path("~/out"),
                threads=1,
            )
        )  # fmt: skip
    expected = (home / "out").resolve()
    assert result.status == "ok"
    assert (expected / "gnomad_annotated.vcf.gz").is_file()
    assert any(
        path.is_relative_to(expected) and path.name == "sample.vcf.gz"
        for path in written
    )
    assert not any(path.is_relative_to(literal) for path in written)
    assert not literal.exists() or list(literal.iterdir()) == []
    assert not any(path.name.startswith(".wgse") for path in expected.iterdir())


def test_1093_pharmcat_reports_keep_the_supplied_plain_symlink_basename(
    tmp_path, pharmcat_env
):
    release = _release(tmp_path / "pharmcat")
    archived = tmp_path / "archive" / "0001.vcf"
    archived.parent.mkdir()
    archived.write_text(
        "\n".join(_view(pharmcat_vcf(tmp_path / "fixture.vcf.gz", SNPS))) + "\n",
        encoding="utf-8",
    )
    source = tmp_path / "sample.vcf"
    try:
        source.symlink_to(archived)
    except OSError as error:
        pytest.skip(f"Symlinks unavailable: {error}")
    output = tmp_path / "out"
    api.health.pgx(
        api.HealthPgxParams(vcf_input=source, pharmcat_dir=release, outdir=output)
    )
    assert (output / "sample.report.html").is_file()
    assert (output / "sample.phenotype.json").is_file()
    assert not (output / "0001.report.html").exists()
    assert list(archived.parent.iterdir()) == [archived]


@pytest.mark.parametrize("backend", ["cli", "api"])
@pytest.mark.parametrize("configured_temp", [False, True])
def test_1093_plain_vcf_copy_uses_owned_output_fallback_and_leaves_inputs_untouched(
    capsys, tmp_path, monkeypatch, backend, configured_temp
):
    lab = tmp_path / "lab"
    lab.mkdir()
    source = lab / "s.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\tc\tA\tG\t50\tPASS\t.\nchr1\t20\td\tA\tT\t5\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    before = _tree(lab)
    output, scratch = tmp_path / "out", tmp_path / "scratch"
    scratch.mkdir()
    with _files_seen_under(scratch, output) as seen:
        if backend == "api":
            if configured_temp:
                monkeypatch.setitem(settings, "temp_directory", str(scratch))
            result = api.vcf.filter(
                api.VcfFilterParams(vcf_input=source, expr="QUAL>20", outdir=output)
            ).to_dict()
        else:
            argv = ["vcf", "filter", "--vcf-input", str(source), "--expr",
                    "QUAL>20", "--outdir", str(output)]  # fmt: skip
            if configured_temp:
                argv += ["--tmp-dir", str(scratch)]
            result = wgsextract_result(capsys, *argv)
    assert result["status"] == "ok", result["error"]
    assert _tree(lab) == before
    assert sorted(p.name for p in output.iterdir()) == [
        "filtered.vcf.gz",
        "filtered.vcf.gz.tbi",
        "manifests",
    ]
    assert _query_ids(output / "filtered.vcf.gz") == ["c"]
    assert any(name.endswith("s.vcf.gz") for name in seen[scratch]) is configured_temp
    assert (
        any(name.endswith("s.vcf.gz") for name in seen[output]) is not configured_temp
    )
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize(
    "filename, equal_mtimes",
    [
        pytest.param("revel.tsv", False, id="immediate"),
        pytest.param("revel.tsv", True, id="equal-mtimes"),
        pytest.param(
            "a" * 226 + ".tsv",
            False,
            id="long-filename",
            marks=pytest.mark.skipif(os.name == "nt", reason="Windows path limit"),
        ),
    ],
)
def test_1093_plain_table_preparation_is_reused_without_writing_beside_input(
    tmp_path: Path, filename: str, equal_mtimes: bool
) -> None:
    plain = tmp_path / filename
    _write_revel(plain, "1\t100\t100\tC\tT\t0.5")
    if equal_mtimes:
        os.utime(plain, (946684800, 946684800))
    prepared = Path(prepare_tabix_annotation(str(plain), "REVEL"))
    assert prepared.name == f"{plain.name}.gz"
    assert not prepared.is_relative_to(tmp_path)
    assert list(tmp_path.iterdir()) == [plain]
    with gzip.open(prepared, "rt", encoding="utf-8") as table:
        assert table.read().endswith("0.5\n")
    if equal_mtimes:
        source = plain.stat()
        os.utime(prepared, ns=(source.st_atime_ns, source.st_mtime_ns))
    before = prepared.stat()
    assert prepare_tabix_annotation(str(plain), "REVEL") == str(prepared)
    after = prepared.stat()
    assert after.st_mtime_ns == before.st_mtime_ns
    assert os.path.samestat(before, after)


@pytest.mark.parametrize("change", ["size", "mtime", "replacement"])
def test_1747_plain_table_preparation_refreshes_changed_input(
    tmp_path: Path, change: str
) -> None:
    plain = tmp_path / "revel.tsv"
    _write_revel(plain, "1\t100\t100\tC\tT\t0.5")
    os.utime(plain, (946684800, 946684800))
    source = plain.stat()
    prepared = prepare_tabix_annotation(str(plain), "REVEL")

    updated = plain.with_suffix(".new") if change == "replacement" else plain
    row = "1\t200\t200\tC\tT\t" + ("0.75" if change == "size" else "0.7")
    _write_revel(updated, row)
    if change != "mtime":
        os.utime(updated, ns=(source.st_atime_ns, source.st_mtime_ns))
    if change == "replacement":
        updated.replace(plain)

    assert prepare_tabix_annotation(str(plain), "REVEL") == prepared
    result = run_command(
        ["tabix", prepared, "1:200-200"],
        capture_output=True,
    )
    assert result.stdout.splitlines() == [row]


def _write_revel(path: Path, row: str) -> None:
    path.write_text(
        f"#Chr\tStart\tEnd\tRef\tAlt\tREVEL\n{row}\n", encoding="utf-8", newline="\n"
    )


def _plain_vcf(path: Path, *, frequency: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    )
    if frequency:
        header += '##INFO=<ID=AF,Number=A,Type=Float,Description="Frequency">\n'
    info = "AF=0.25" if frequency else "."
    path.write_text(
        header
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + f"chr1\t10\trs10\tA\tG\t50\tPASS\t{info}\tGT\t0/1\n"
        + f"chr1\t30\trs30\tA\tT\t50\tPASS\t{info}\tGT\t0/1\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


@pytest.mark.parametrize("alias", [False, True], ids=["plain", "symlink"])
def test_1093_region_table_keeps_original_name_provenance_and_default_outputs(
    tmp_path, capsys, alias
):
    source = _plain_vcf(tmp_path / "lab" / "sample.vcf")
    if alias:
        archived = tmp_path / "archive" / "0001.vcf"
        archived.parent.mkdir()
        source.rename(archived)
        try:
            source.symlink_to(archived)
        except OSError as error:
            pytest.skip(f"Symlinks unavailable: {error}")
    original = source.read_bytes()
    result = wgsextract_result(
        capsys, "vcf", "export", "--vcf-input", str(source), "--region", "chr1:1-20"
    )
    assert result["status"] == "ok", result["error"]
    output = source.parent / "WGSEv6"
    assert (output / "sample_variants.tsv").is_file()
    with closing(sqlite3.connect(output / "sample_variants.sqlite")) as db:
        assert db.execute("SELECT pos FROM variants").fetchall() == [(10,)]
        metadata = dict(db.execute("SELECT key, value FROM metadata"))
    assert metadata["input"] == str(source)
    assert metadata["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert source.read_bytes() == original
    assert not any(p.name.startswith(".wgse") for p in output.iterdir())
    assert sorted(p.name for p in source.parent.iterdir()) == ["WGSEv6", "sample.vcf"]


def test_1093_annotation_manifest_keeps_the_supplied_plain_resource_path(
    tmp_path, capsys
):
    source = _plain_vcf(tmp_path / "lab" / "sample.vcf")
    annotation = _plain_vcf(tmp_path / "resources" / "frequencies.vcf", frequency=True)
    result = wgsextract_result(
        capsys, "annotate", "custom", "--vcf-input", str(source),
        "--ann-vcf", str(annotation), "--cols", "INFO/AF",
        "--outdir", str(tmp_path / "out"),
    )  # fmt: skip
    assert result["status"] == "ok", result["error"]
    recorded = next(item for item in result["inputs"] if item["role"] == "annotation")
    assert recorded["path"] == str(annotation)
    assert Path(recorded["path"]).is_file()
    assert list(annotation.parent.iterdir()) == [annotation]


@pytest.mark.parametrize("reference_source", ["adjacent", "manifest"])
def test_1093_plain_proband_keeps_adjacent_gvcf_reference_evidence(
    tmp_path, capsys, _prepared_assets, reference_source
):
    lab = tmp_path / "lab"
    lab.mkdir()
    library = tmp_path / "library"
    library.mkdir()
    ref_folder = lab if reference_source == "adjacent" else tmp_path / "reference"
    ref = _copy_fasta(_prepared_assets, "ref_100k.fa", ref_folder / "ref.fa")
    if reference_source == "manifest":
        (lab / "manifest.json").write_text(
            json.dumps({"files": {"ref": str(ref)}}), encoding="utf-8"
        )
    trio_src = _prepared_assets / "trio"
    plain = lab / "child.vcf"
    shutil.copy2(trio_src / "child.vcf", plain)
    for name in (
        "mother.vcf.gz",
        "mother.vcf.gz.tbi",
        "father.vcf.gz",
        "father.vcf.gz.tbi",
    ):
        shutil.copy2(trio_src / name, lab / name)
    mother = str(lab / "mother.vcf.gz")
    father = str(lab / "father.vcf.gz")
    result = wgsextract_result(
        capsys, "vcf", "trio", "--proband", str(plain),
        "--mother", mother, "--father", father, "--mode", "denovo",
        "--outdir", str(tmp_path / "out"), "--ref", str(library),
    )  # fmt: skip
    assert result["status"] == "ok", result["error"]
    assert _query_id_and_gts(tmp_path / "out" / "trio_denovo.vcf.gz") == [
        "dn",
        "0/1",
        "0/0",
        "0/0",
    ]
    assert not any(w["code"] == "gvcf_reference_missing" for w in result["warnings"])
    assert not Path(str(plain) + ".gz").exists()


@pytest.mark.parametrize("use_tmp", [False, True], ids=["output-fallback", "tmp-dir"])
@pytest.mark.parametrize("resource_format", ["vcf", "tsv"])
def test_1093_resource_cache_survives_run_cleanup_and_temporary_copy_identities(
    tmp_path, capsys, monkeypatch, _prepared_assets, use_tmp, resource_format
):
    source = _plain_vcf(tmp_path / "lab" / "sample.vcf")
    annotation = _plain_vcf(tmp_path / "resources" / "gnomad.vcf", frequency=True)
    if resource_format == "tsv":
        annotation.unlink()
        annotation = annotation.with_suffix(".tsv")
        annotation.write_text(
            "#CHROM\tPOS\tREF\tALT\tAF\nchr1\t10\tA\tG\t0.25\n", encoding="utf-8"
        )
    ref = _copy_fasta(_prepared_assets, "ref_1k.fa", tmp_path / "reference" / "ref.fa")
    scratch, output = tmp_path / "scratch", tmp_path / "out"
    scratch.mkdir()
    options = ["--tmp-dir", str(scratch)] if use_tmp else []
    real_replace = os.replace

    def cross_volume(source_path, destination):
        if Path(source_path).is_relative_to(scratch) and not Path(
            destination
        ).is_relative_to(scratch):
            raise OSError(errno.EXDEV, "separate temporary volume")
        real_replace(source_path, destination)

    if use_tmp:
        monkeypatch.setattr(os, "replace", cross_volume)
    for cached in (False, True):
        result = wgsextract_result(
            capsys, "annotate", "gnomad", "--vcf-input", str(source),
            "--gnomad-file", str(annotation), "--ref", str(ref),
            "--outdir", str(output), "--threads", "1", *options,
        )  # fmt: skip
        assert result["status"] == "ok", result["error"]
        assert result["metrics"]["annotation_normalization_cache_hit"] is cached
        assert (
            _query_gnomad_af(output / "gnomad_annotated.vcf.gz", "chr1", 10) == "0.25"
        )
        assert list(scratch.iterdir()) == []
        assert sorted(p.name for p in output.iterdir()) == [
            "gnomad_annotated.vcf.gz",
            "gnomad_annotated.vcf.gz.tbi",
            "manifests",
        ]
    assert list(source.parent.iterdir()) == [source]
    assert list(annotation.parent.iterdir()) == [annotation]
