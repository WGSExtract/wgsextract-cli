import argparse
import gzip
import hashlib
import io
import shutil
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pyliftover import LiftOver

from scripts.microarray_aadr_markers import build_markers
from tests.fakes._subprocess_shim import _CompletedProcess
from tests.fast_htslib_queries import (
    _configured_cacheable_path,
    _matches_resolved_tool,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import needs_tools
from tests.microarray_helpers import install_all_sites, microarray_params
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index_text, fast_run_wgsextract
from wgsextract_cli.commands.microarray import make as microarray
from wgsextract_cli.core import aadr_resources, process_registry
from wgsextract_cli.core.microarray import aadr
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import WGSExtractError, run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _try_in_process_bgzip_file(
    cmd: list[str],
    stdout: Any,
    *,
    bgzip_expected: Path | None,
    path_env: str | None = None,
) -> bool:
    """Handle exact ``bgzip [-@ N] -c <file>`` to a binary writable stream via libhts."""
    if _pysam is None or stdout is None or not hasattr(stdout, "write"):
        return False
    if "b" not in getattr(stdout, "mode", ""):
        return False
    if (
        not cmd
        or _matches_resolved_tool(cmd[0], bgzip_expected, path_env=path_env) is None
    ):
        return False
    args = cmd[1:]
    if len(args) == 4 and args[0] == "-@" and args[2] == "-c":
        source = Path(args[3])
    elif len(args) == 2 and args[0] == "-c":
        source = Path(args[1])
    else:
        return False
    if not source.is_file():
        return False
    with tempfile.TemporaryDirectory(prefix="wgse_test_bgzip_") as tmpdir:
        tmp_bgz = Path(tmpdir) / "out.bgz"
        with _pysam.BGZFile(str(tmp_bgz), "wb") as sink:
            sink.write(source.read_bytes())
        stdout.write(tmp_bgz.read_bytes())
        stdout.flush()
    return True


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    bcftools_expected = _configured_cacheable_path("bcftools")
    bgzip_expected = _configured_cacheable_path("bgzip")
    install_fast_htslib_queries(monkeypatch)
    if bcftools_expected is None and bgzip_expected is None:
        return
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        env = kwargs.get("env")
        path_env = env.get("PATH") if isinstance(env, Mapping) else None
        if (
            same_cwd
            and len(cmd_list) == 5
            and cmd_list[1:4] == ["view", "-h", "--no-version"]
            and _matches_resolved_tool(
                cmd_list[0], bcftools_expected, path_env=path_env
            )
            is not None
        ):
            cmd_list = [cmd_list[0], "view", "--no-version", "-h", cmd_list[4]]
            return prev_spawn(self, name, cmd_list, **kwargs)
        if (
            same_cwd
            and kwargs.get("factory") is None
            and kwargs.get("stdin") is None
            and _try_in_process_bgzip_file(
                cmd_list,
                kwargs.get("stdout"),
                bgzip_expected=bgzip_expected,
                path_env=path_env,
            )
        ):
            return _CompletedProcess(cmd_list, 0)
        return prev_spawn(self, name, cmd, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(scope="module")
def _cached_fastas(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("aadr-fastas")


def _copy_cached_fasta(cache_dir: Path, key: str, dest: Path, build_text: str) -> Path:
    src = cache_dir / f"{key}.fa"
    src_fai = Path(f"{src}.fai")
    if not src_fai.is_file():
        src.write_text(build_text, encoding="utf-8")
        run_command(["samtools", "faidx", str(src)])
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    shutil.copyfile(src_fai, Path(f"{dest}.fai"))
    return dest


@needs_tools("bcftools", "samtools", "bgzip", "tabix")
def test_issue_1043_aadr_forward_chain_edit_recomputes_genotypes(
    tmp_path, markers, _cached_fastas
):
    from wgsextract_cli import api

    library = tmp_path / "library"
    library.mkdir()
    ref = _copy_cached_fasta(
        _cached_fastas, "hs38_1000", library / "hs38.fa", ">chr1\n" + "A" * 1000 + "\n"
    )
    chain = library / "GRCh37_to_GRCh38.chain.gz"
    chain.write_bytes(
        gzip.compress(b"chain 1 chr1 1000 + 0 900 chr1 1000 + 0 900 1\n900\n\n")
    )
    source = fast_bgzip_index_text(
        tmp_path / "sample.vcf.gz",
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t100\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t0/0:30:60\n"
        "chr1\t200\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t1/1:30:60\n",
    )
    out = tmp_path / "out"
    params = api.MicroarrayMakeParams(
        input=Path(source), ref=ref, outdir=out, formats="aadr_ho", threads=1
    )
    api.microarray.make(params)
    aadr_zip = out / "sample_AADR_ho.zip"
    assert (
        zipfile.ZipFile(aadr_zip)
        .read("sample_AADR_ho.geno")
        .decode("utf-8")
        .splitlines()[0]
        == "2"
    )
    chain.write_bytes(
        gzip.compress(b"chain 1 chr1 1000 + 0 900 chr1 1000 + 100 1000 1\n900\n\n")
    )
    result = api.microarray.make(params)
    assert (
        zipfile.ZipFile(aadr_zip)
        .read("sample_AADR_ho.geno")
        .decode("utf-8")
        .splitlines()[0]
        == "0"
    )
    assert all(not output.metrics.get("reused") for output in result.outputs)


def test_2609_missing_aadr_chain_is_refused_never_fetched(tmp_path, monkeypatch):
    """#2609: the GRCh37_to_GRCh38 chain ships with reference bootstrap v1;
    a missing one is refused with the bootstrap hint, never downloaded, and a
    copy beside the outputs (older releases fetched one there) is not read."""
    from wgsextract_cli.core.ref_library import downloads

    monkeypatch.setattr(
        downloads, "download_file", lambda *a, **kw: pytest.fail("download")
    )
    library, outdir = tmp_path / "library", tmp_path / "out"
    library.mkdir()
    outdir.mkdir()
    (outdir / "GRCh37_to_GRCh38.chain.gz").write_bytes(
        gzip.compress(b"chain 1 chr1 1000 + 0 900 chr1 1000 + 0 900 1\n900\n\n")
    )
    with pytest.raises(WGSExtractError, match="GRCh37_to_GRCh38.*data get bootstrap"):
        aadr.aadr_lifter("hg38", str(outdir), str(library))
    assert aadr.aadr_lifter("hg19", str(outdir), str(library)) is None


@pytest.fixture
def markers(tmp_path, monkeypatch):
    source = tmp_path / "markers.tsv.gz"
    with gzip.open(source, "wt", encoding="utf-8") as stream:
        stream.write(
            "# AADR test markers\n"
            "rs1\t1\t0.01\t100\tA\tG\t1\n"
            "rs2\t1\t0.02\t200\tC\tT\t0\n"
            "rs3\t1\t0.03\t300\tG\tA\t1\n"
            "rs4\t1\t0.04\t400\tA\tC\t0\n"
            "rs5\t23\t0.05\t500\tA\tG\t1\n"
        )
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    monkeypatch.setattr(aadr_resources, "AADR_HO_1240K_SHA256", digest)
    monkeypatch.setattr(
        aadr_resources, "aadr_ho_1240k_path", lambda _reflib=None: source
    )
    monkeypatch.setattr(aadr, "aadr_ho_1240k_path", lambda _reflib=None: source)
    return source


@pytest.fixture
def installed_2m(tmp_path, markers, monkeypatch):
    library = tmp_path / "library"
    source = aadr_resources.aadr_2m_path(str(library))
    source.parent.mkdir(parents=True)
    source.write_bytes(
        gzip.compress(
            (
                "rs1 1 0.001 100 A G\n"
                "new_probe 1 0.0015 150 T C\n"
                "rs2 1 0.002 200 C T\n"
                "rs3 1 0.003 300 G A\n"
                "rs4 1 0.004 400 A C\n"
                "rs5 23 0.005 500 A G\n"
                "new_probe_x 23 0.0055 550 T C\n"
            ).encode("ascii")
        )
    )
    monkeypatch.setattr(
        aadr_resources,
        "AADR_2M_GZ_SHA256",
        hashlib.sha256(source.read_bytes()).hexdigest(),
    )
    return library


def test_2m_projection_preserves_calls_but_uses_its_own_genetic_map(
    tmp_path, installed_2m
):
    calls = tmp_path / "calls.txt"
    calls.write_text(
        "rs1\t1\t100\tAA\nnew_probe\t1\t150\tTC\n"
        "rs2\t1\t200\tCT\nrs3\t1\t300\tAA\nrs4\t1\t400\tAG\nrs5\tX\t500\tG\n",
        encoding="utf-8",
    )
    old = str(tmp_path / "old")
    new = str(tmp_path / "new")
    aadr.write_aadr_outputs("1240k", str(calls), old)
    aadr.write_aadr_outputs("2m", str(calls), new, reflib_dir=str(installed_2m))
    old_snps = [
        line.split()
        for line in Path(old + ".snp").read_text(encoding="utf-8").splitlines()
    ]
    new_snps = [
        line.split()
        for line in Path(new + ".snp").read_text(encoding="utf-8").splitlines()
    ]
    old_geno = Path(old + ".geno").read_text(encoding="utf-8").splitlines()
    new_geno = Path(new + ".geno").read_text(encoding="utf-8").splitlines()
    projected = {
        row[0]: genotype for row, genotype in zip(new_snps, new_geno, strict=True)
    }
    assert [projected[row[0]] for row in old_snps] == old_geno
    assert new_snps[0] == ["rs1", "1", "0.001", "100", "A", "G"]
    assert (
        Path(new + ".bim").read_text(encoding="utf-8").splitlines()[0]
        == "1\trs1\t0.100\t100\tA\tG"
    )
    assert old_snps[0][2] == "0.01"
    legacy_bytes = {
        ext: Path(old + ext).read_bytes()
        for ext in (".bed", ".bim", ".fam", ".geno", ".snp", ".ind")
    }
    aadr.write_aadr_outputs("1240k", str(calls), old, reflib_dir=str(installed_2m))
    assert all(
        Path(old + ext).read_bytes() == data for ext, data in legacy_bytes.items()
    )


@needs_tools("bgzip", "tabix")
def test_2m_selected_with_ho_builds_the_superset_not_the_legacy_target(
    tmp_path, installed_2m
):
    panels = [aadr.aadr_panel(key) for key in ("AADR-2M", "aadr_ho")]
    assert panels == ["2m", "ho"]
    target = aadr.build_aadr_target(
        panels, str(tmp_path), None, reflib_dir=str(installed_2m)
    )
    with gzip.open(target, "rt", encoding="utf-8") as stream:
        assert "chr1\t150\tnew_probe\n" in stream.read()
    legacy = aadr.build_aadr_target(["ho"], str(tmp_path), None)
    with gzip.open(legacy, "rt", encoding="utf-8") as stream:
        assert "new_probe" not in stream.read()


def test_missing_or_corrupt_2m_never_downloads_or_repairs_at_runtime(
    tmp_path, installed_2m, monkeypatch
):
    monkeypatch.setattr(
        aadr_resources,
        "download_file",
        lambda *a, **kw: pytest.fail("runtime download"),
    )
    with pytest.raises(WGSExtractError, match="not installed"):
        aadr.write_aadr_outputs(
            "2m",
            "not_read",
            str(tmp_path / "missing"),
            reflib_dir=str(tmp_path / "absent"),
        )
    source = aadr_resources.aadr_2m_path(str(installed_2m))
    source.write_text("corrupt\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="SHA256 mismatch"):
        list(aadr.aadr_markers("2m", str(installed_2m)))
    assert source.read_text(encoding="utf-8") == "corrupt\n"
    assert not list(tmp_path.glob("missing*"))


def test_explicit_install_uses_verified_shared_fetch_and_is_idempotent(
    tmp_path, monkeypatch
):
    ho_bytes = gzip.compress(b"# AADR\nrs1\t1\t0.01\t100\tA\tG\t1\n")
    two_m_bytes = gzip.compress(b"rs1 1 0.001 100 A G\n")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, payload in (
            (f"aadr/{aadr_resources.AADR_HO_1240K_FILENAME}", ho_bytes),
            (f"aadr/{aadr_resources.AADR_2M_GZ_FILENAME}", two_m_bytes),
            (f"aadr/{aadr_resources.AADR_README_FILENAME}", b"CC0\n"),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    archive_bytes = buf.getvalue()
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    monkeypatch.setattr(aadr_resources, "AADR_ARCHIVE_SHA256", archive_sha)
    monkeypatch.setattr(
        aadr_resources, "AADR_HO_1240K_SHA256", hashlib.sha256(ho_bytes).hexdigest()
    )
    monkeypatch.setattr(
        aadr_resources, "AADR_2M_GZ_SHA256", hashlib.sha256(two_m_bytes).hexdigest()
    )
    fetched = []

    def fetch(url, dest, **kwargs):
        fetched.append((url, kwargs))
        Path(dest).write_bytes(archive_bytes)
        return True

    monkeypatch.setattr(aadr_resources, "download_file", fetch)
    ho_path, two_m_path = aadr_resources.install_aadr_panels(str(tmp_path))
    assert ho_path.read_bytes() == ho_bytes
    assert two_m_path.read_bytes() == two_m_bytes
    assert aadr_resources.install_aadr_panels(str(tmp_path)) == (ho_path, two_m_path)
    assert len(fetched) == 1
    assert fetched[0][1]["expected_sha256"] == archive_sha


def test_2m_grch38_reads_the_library_chain(tmp_path):
    library = tmp_path / "library"
    library.mkdir()
    (library / "GRCh37_to_GRCh38.chain.gz").write_bytes(
        gzip.compress(b"chain 1000 chr1 1000 + 0 500 chr1 1100 + 100 600 1\n500\n\n")
    )
    lifter = aadr.aadr_lifter("hg38", str(tmp_path / "out"), str(library))
    assert lifter is not None
    assert lifter.convert_coordinate("chr1", 10)[0][:2] == ("chr1", 110)


def _fasta(path: Path, cache_dir: Path, chroms=("chr1",), length=600) -> Path:
    key = f"plain_{'_'.join(chroms)}_{length}"
    text = "".join(f">{chrom}\n{'A' * length}\n" for chrom in chroms)
    return _copy_cached_fasta(cache_dir, key, path, text)


def _plain_vcf(path: Path) -> Path:
    path.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=600>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT\t1/1\n",
        encoding="utf-8",
    )
    return path


@needs_tools("bcftools", "bgzip", "tabix", "samtools")
def test_mixed_2m_vendor_preflights_chain_before_consumer_target_build(
    tmp_path, installed_2m, monkeypatch, _cached_fastas
):
    fasta = _fasta(installed_2m / "genomes" / "hg38.fa", _cached_fastas)
    vcf = _plain_vcf(tmp_path / "input.vcf")
    from wgsextract_cli.core.ref_library import downloads

    monkeypatch.setattr(
        downloads, "download_file", lambda *a, **kw: pytest.fail("download")
    )
    output = tmp_path / "not_created"
    with pytest.raises(WGSExtractError, match="GRCh37_to_GRCh38.*data get bootstrap"):
        fast_run_wgsextract(
            "microarray", "make", "--input", str(vcf), "--ref", str(fasta),
            "--formats", "aadr_2m,23andme_v5", "--outdir", str(output),
        )  # fmt: skip
    assert not output.exists()


@needs_tools("bcftools", "bgzip", "tabix", "samtools")
@pytest.mark.parametrize("chroms", [("chr1", "chrX"), ("1", "X")])
@pytest.mark.parametrize(
    ("legacy_fill", "legacy_alt", "legacy_gt"),
    [(False, "G", "1/1"), (True, "G", "1/1"), (True, "AT", "0/0")],
    ids=["default", "reference-fill", "issue-1249-indel-only"],
)
def test_sparse_vcf_2m_only_hit_does_not_reference_fill_legacy_panels(
    tmp_path,
    installed_2m,
    _cached_fastas,
    chroms,
    legacy_fill,
    legacy_alt,
    legacy_gt,
):
    sequence = list("A" * 600)
    sequence[199], sequence[299], sequence[549] = "C", "G", "T"
    fasta = _copy_cached_fasta(
        _cached_fastas,
        f"sparse_{'_'.join(chroms)}",
        installed_2m / "genomes" / "hg19.fa",
        "".join(f">{chrom}\n{''.join(sequence)}\n" for chrom in chroms),
    )
    compressed = fast_bgzip_index_text(
        tmp_path / "input.vcf.gz",
        "##fileformat=VCFv4.2\n"
        + "".join(f"##contig=<ID={chrom},length=600>\n" for chrom in chroms)
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n"
        f"{chroms[0]}\t100\trs1\tA\t{legacy_alt}\t.\tPASS\t.\tGT:DP:GQ\t{legacy_gt}:30:60\n"
        f"{chroms[1]}\t550\tnew_probe_x\tT\tC\t.\tPASS\t.\tGT:DP:GQ\t0/1:30:60\n",
    )
    args = argparse.Namespace(
        input=compressed,
        ref=str(fasta),
        outdir=str(tmp_path / "legacy"),
        threads="1",
        region=None,
        formats="aadr_1240k,aadr_ho",
        parallel=False,
        ref_vcf_tab=None,
        ploidy_file=None,
        **(
            {
                "assume_hom_ref": True,
                "min_dp": 0,
                "min_gq": 0,
                "exclude_filtered": False,
            }
            if legacy_fill
            else {}
        ),
    )
    result = CommandResult(command="microarray")
    with collecting(result):
        microarray.run(args)
    assert result.provenance.reference is not None
    assert result.provenance.reference.path == str(fasta.absolute())
    assert result.provenance.reference.build == "hg19"

    def _zip_members(folder: Path, prefix: str) -> dict[str, bytes]:
        with zipfile.ZipFile(folder / f"{prefix}.zip") as zf:
            return {
                name: zf.read(name)
                for name in zf.namelist()
                if not name.endswith(".provenance.txt")
            }

    baseline_ho = _zip_members(tmp_path / "legacy", "input_AADR_ho")
    baseline_1240k = _zip_members(tmp_path / "legacy", "input_AADR_1240k")
    args.formats = "aadr_2m,aadr_1240k,aadr_ho"
    args.outdir = str(tmp_path / "mixed")
    microarray.run(args)
    mixed_ho = _zip_members(tmp_path / "mixed", "input_AADR_ho")
    mixed_1240k = _zip_members(tmp_path / "mixed", "input_AADR_1240k")
    mixed_2m = _zip_members(tmp_path / "mixed", "input_AADR_2m")
    if legacy_alt == "AT":
        dosages = mixed_ho["input_AADR_ho.geno"].decode("utf-8").splitlines()
        assert dosages[:2] == ["9", "9"]  # rs1 is indel-only; rs2 is absent.
    assert len(baseline_ho) == 6
    assert len(baseline_1240k) == 6
    assert mixed_ho == baseline_ho
    assert mixed_1240k == baseline_1240k
    assert mixed_ho["input_AADR_ho.geno"].decode("utf-8").splitlines()[-1] == "9"
    snps = mixed_2m["input_AADR_2m.snp"].decode("utf-8").splitlines()
    genotypes = mixed_2m["input_AADR_2m.geno"].decode("utf-8").splitlines()
    projected = {
        snp.split()[0]: genotype for snp, genotype in zip(snps, genotypes, strict=True)
    }
    assert projected["rs5"] == ("2" if legacy_fill else "9")
    assert projected["new_probe_x"] == "1"


@needs_tools("bcftools", "bgzip", "tabix", "samtools")
@pytest.mark.parametrize("genome", ["chm13v2.0.fa", "custom.fa"])
def test_unsupported_2m_build_fails_before_data_fetch_or_calling(
    tmp_path, genome, _cached_fastas
):
    fasta = _fasta(tmp_path / "library" / "genomes" / genome, _cached_fastas)
    vcf = _plain_vcf(tmp_path / "input.vcf")
    output = tmp_path / "not_created"
    # 2M isn't installed either: the build must be rejected first.
    with pytest.raises(WGSExtractError, match="2M requires GRCh37 or GRCh38"):
        fast_run_wgsextract(
            "microarray", "make", "--input", str(vcf), "--ref", str(fasta),
            "--formats", "aadr_2m", "--outdir", str(output),
        )  # fmt: skip
    assert not output.exists()


def test_overlapping_aadr_exports_do_not_share_staging_files(tmp_path, markers):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("rs1\t1\t100\tAA\n", encoding="utf-8")
    second.write_text("rs1\t1\t100\tGG\n", encoding="utf-8")
    prefix = str(tmp_path / "kit")

    class InterleavedLifter:
        def convert_coordinate(self, chrom, position):
            if position == 99:
                aadr.write_aadr_outputs("ho", str(second), prefix, sample_id="second")
                assert Path(prefix + ".geno").read_text(encoding="utf-8") == "0\n9\n9\n"
            return [(chrom, position, "+")]

    aadr.write_aadr_outputs(
        "ho", str(first), prefix, sample_id="first", lifter=InterleavedLifter()
    )
    assert Path(prefix + ".geno").read_text(encoding="utf-8") == "2\n9\n9\n"
    assert Path(prefix + ".ind").read_text(encoding="utf-8").startswith("first\t")
    assert Path(prefix + ".fam").read_text(encoding="utf-8").startswith("0 first ")


def test_outputs_preserve_aadr_alleles_order_and_reference_dosage(tmp_path, markers):
    calls = tmp_path / "kit.txt"
    calls.write_text(
        "# RSID CHROM POS RESULT\n"
        "different_id\tchr1\t100\tAA\n"
        "rs2\t1\t200\tTC\n"
        "rs3\t1\t300\tAA\n"
        "rs4\t1\t400\tAG\n"
        "rs5\tX\t500\tG\n",
        encoding="utf-8",
    )
    prefix = str(tmp_path / "kit")
    counts = aadr.write_aadr_outputs("1240k", str(calls), prefix, sex="M")
    assert counts == {"markers": 5, "called": 4, "incompatible": 1}
    assert Path(prefix + ".geno").read_text(encoding="utf-8") == "2\n1\n0\n9\n0\n"
    assert Path(prefix + ".bed").read_bytes() == b"\x6c\x1b\x01\x00\x02\x03\x01\x03"
    assert Path(prefix + ".snp").read_text(encoding="utf-8").splitlines()[:2] == [
        "rs1\t1\t0.01\t100\tA\tG",
        "rs2\t1\t0.02\t200\tC\tT",
    ]
    assert (
        Path(prefix + ".bim").read_text(encoding="utf-8").splitlines()[0]
        == "1\trs1\t1.00\t100\tA\tG"
    )
    assert Path(prefix + ".fam").read_text(encoding="utf-8") == "0 sample 0 0 1 -9\n"
    assert Path(prefix + ".ind").read_text(encoding="utf-8") == "sample\tM\tUnknown\n"
    assert not list(tmp_path.glob("*.tmp"))


def test_ho_filters_without_reordering_and_missing_sites_are_not_imputed(
    tmp_path, markers
):
    calls = tmp_path / "kit.txt"
    calls.write_text("rs1\t1\t100\tAG\n", encoding="utf-8")
    prefix = str(tmp_path / "ho")
    aadr.write_aadr_outputs("ho", str(calls), prefix)
    assert Path(prefix + ".geno").read_text(encoding="utf-8") == "1\n9\n9\n"
    assert [
        line.split()[0]
        for line in Path(prefix + ".snp").read_text(encoding="utf-8").splitlines()
    ] == ["rs1", "rs3", "rs5"]
    assert list(aadr.aadr_markers("1240k_ho")) == list(aadr.aadr_markers("1240k"))


@pytest.mark.parametrize("genotype", ["--", "A-", "NN", "AT", "", "AAA"])
def test_invalid_or_out_of_panel_alleles_are_missing(genotype):
    assert aadr.reference_dosage(genotype, "A", "G") == "9"


@pytest.mark.parametrize("sample_id", ["", "../sample", "a b", "a\nb", "é", "a" * 40])
def test_unsafe_sample_labels_fail_before_output(tmp_path, sample_id):
    with pytest.raises(WGSExtractError, match="aadr-sample-id"):
        aadr.write_aadr_outputs(
            "ho", "nonexistent", str(tmp_path / "kit"), sample_id=sample_id
        )
    assert not list(tmp_path.iterdir())


def test_conflicting_calls_at_one_coordinate_are_missing(tmp_path, markers):
    calls = tmp_path / "kit.txt"
    calls.write_text("rs1\t1\t100\tAA\nother\tchr1\t100\tGG\n", encoding="utf-8")
    prefix = str(tmp_path / "conflict")
    aadr.write_aadr_outputs("ho", str(calls), prefix)
    assert Path(prefix + ".geno").read_text(encoding="utf-8") == "9\n9\n9\n"


def test_grch38_forward_mapping_and_inversion_keep_grch37_output(tmp_path, markers):
    chain = tmp_path / "hg19ToHg38.chain"
    chain.write_text(
        "chain 1000 chr1 1000 + 0 1000 chr1 1100 - 0 1000 1\n1000\n\n", encoding="utf-8"
    )
    lifter = LiftOver(str(chain))
    calls = tmp_path / "kit.txt"
    # GRCh37 A/G -> GRCh38 T/C on the inverted chain.
    calls.write_text("rs1\t1\t1001\tTT\nrs2\t1\t901\tGA\n", encoding="utf-8")
    prefix = str(tmp_path / "inverted")
    aadr.write_aadr_outputs("1240k", str(calls), prefix, lifter=lifter)
    assert Path(prefix + ".geno").read_text(encoding="utf-8") == "2\n1\n9\n9\n9\n"
    assert (
        Path(prefix + ".snp").read_text(encoding="utf-8").splitlines()[0]
        == "rs1\t1\t0.01\t100\tA\tG"
    )


@pytest.mark.parametrize(
    "hits", [[("chr1", 99, "+"), ("chr2", 99, "+")], [("chr1_alt", 99, "+")]]
)
def test_ambiguous_or_alt_contig_liftover_is_not_used(tmp_path, markers, hits):
    class Lifter:
        def convert_coordinate(self, *_):
            return hits

    calls = tmp_path / "kit.txt"
    calls.write_text("rs1\t1\t100\tAA\nrs1\t1_alt\t100\tAA\n", encoding="utf-8")
    prefix = str(tmp_path / "lifted")
    aadr.write_aadr_outputs("ho", str(calls), prefix, lifter=Lifter())
    assert Path(prefix + ".geno").read_text(encoding="utf-8") == "9\n9\n9\n"


def test_installed_chain_is_reused_read_only_without_a_download(
    tmp_path, markers, monkeypatch
):
    library = tmp_path / "library"
    library.mkdir()
    chain = library / "GRCh37_to_GRCh38.chain.gz"
    chain.write_bytes(
        gzip.compress(b"chain 1000 chr1 1000 + 0 500 chr1 1100 + 100 600 1\n500\n\n")
    )
    from wgsextract_cli.core.ref_library import downloads

    monkeypatch.setattr(
        downloads, "download_file", lambda *_: pytest.fail("must not download")
    )
    out = tmp_path / "not_created"
    lifter = aadr.aadr_lifter("hg38", str(out), str(library))
    calls = tmp_path / "kit.txt"
    calls.write_text("rs1\t1\t200\tAA\n", encoding="utf-8")  # rs1 is GRCh37 chr1:100
    prefix = str(tmp_path / "lifted")
    aadr.write_aadr_outputs("ho", str(calls), prefix, lifter=lifter)
    assert Path(prefix + ".geno").read_text(encoding="utf-8") == "2\n9\n9\n"
    assert not out.exists()


@needs_tools("bgzip", "tabix")
@pytest.mark.parametrize("suffix", [".gz", ".bgz"])
def test_separate_target_keeps_legacy_ids_and_does_not_modify_source(
    tmp_path, markers, suffix
):
    original = tmp_path / ("legacy.tab" + suffix)
    with gzip.open(original, "wt", encoding="utf-8") as stream:
        stream.write("#CHROM\tPOS\tID\nchr1\t100\told_id\nchr20\t100\trs20\n")
    before = original.read_bytes()
    target = aadr.build_aadr_target(["ho"], str(tmp_path), None, str(original))
    assert original.read_bytes() == before
    with gzip.open(target, "rt", encoding="utf-8") as stream:
        text = stream.read()
    assert "chr1\t100\told_id\n" in text
    assert "chr1\t300\trs3\n" in text
    assert "chrX\t500\trs5\n" in text
    assert "chr20\t100\trs20\n" in text
    assert "chr1\t200\trs2\n" not in text
    before_target = Path(target).read_bytes()
    second = aadr.build_aadr_target(["1240k"], str(tmp_path), None)
    assert second != target
    assert Path(target).read_bytes() == before_target
    assert Path(target + ".tbi").is_file()
    with gzip.open(second, "rt", encoding="utf-8") as stream:
        assert "chr1\t200\trs2\n" in stream.read()


def test_marker_builder_rejects_panel_conflicts_and_has_no_genotypes(tmp_path):
    panel = tmp_path / "1240k.snp"
    ho = tmp_path / "ho.snp"
    out = tmp_path / "out.tsv.gz"
    panel.write_text("rs1 1 0.01 100 A G\nrs2 2 0.02 200 C T\n", encoding="utf-8")
    ho.write_text("rs1 1 0.01 100 A G\n", encoding="utf-8")
    assert build_markers(panel, ho, out) == 2
    with gzip.open(out, "rt", encoding="utf-8") as stream:
        assert stream.read().splitlines()[1:] == [
            "rs1\t1\t0.01\t100\tA\tG\t1",
            "rs2\t2\t0.02\t200\tC\tT\t0",
        ]
    first = out.read_bytes()
    build_markers(panel, ho, out)
    assert out.read_bytes() == first
    ho.write_text("rs1 1 0.01 100 G A\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Panels disagree"):
        build_markers(panel, ho, out)
    assert out.read_bytes() == first


def test_aadr_dispatch_uses_input_build_calls_without_reverse_chain(tmp_path, markers):
    calls = tmp_path / "input_CombinedKit.txt"
    calls.write_text("rs1\t1\t100\tAA\n", encoding="utf-8")
    library = tmp_path / "library"
    library.mkdir()
    chain = library / "GRCh37_to_GRCh38.chain.gz"
    chain.write_bytes(
        gzip.compress(b"chain 1000 chr1 1000 + 0 1000 chr1 1000 + 0 1000 1\n1000\n\n")
    )
    microarray._convert_microarray_outputs(
        params=microarray_params(formats="AADR-HO,aadr_ho"),
        outdir=str(tmp_path),
        base_name="input",
        lib=SimpleNamespace(build="hg38", liftover_chain=None, root=str(library)),
        combined_kit_txt=str(calls),
        ref_fasta=str(library / "hg38.fa"),
        start_total=time.time(),
        aadr_liftover=LiftOver(str(chain)),
    )
    with zipfile.ZipFile(tmp_path / "input_AADR_ho.zip") as zf:
        assert zf.read("input_AADR_ho.geno").decode("utf-8") == "2\n9\n9\n"
    assert not (tmp_path / "input_CombinedKit_hg19.txt").exists()


@pytest.mark.parametrize("build", [None, "t2t", "unknown"])
def test_aadr_requires_a_known_supported_build(tmp_path, build):
    with pytest.raises(WGSExtractError, match="known GRCh37 or GRCh38"):
        aadr.aadr_lifter(build, str(tmp_path))


def test_a_bad_marker_table_leaves_no_partial_outputs(tmp_path, markers, monkeypatch):
    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    with gzip.open(markers, "at", encoding="utf-8") as stream:
        stream.write("malformed\n")
    monkeypatch.setattr(
        aadr_resources,
        "AADR_HO_1240K_SHA256",
        hashlib.sha256(markers.read_bytes()).hexdigest(),
    )
    with pytest.raises(ValueError):
        aadr.write_aadr_outputs("ho", str(calls), str(tmp_path / "broken"))
    assert not list(tmp_path.glob("broken*"))


@needs_tools("bcftools", "bgzip", "tabix", "samtools")
@pytest.mark.parametrize(
    ("records", "expected", "policy"),
    [
        (
            "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT\t0/0\n"
            "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT\t1/1\n"
            "chr1\t300\trs3\tG\tA\t.\tPASS\t.\tGT\t0/1\n",
            "9\n1\n9\n",
            {},
        ),
        (
            "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT\t0/0\n"
            "chr1\t300\trs3\tG\tGA\t.\tPASS\t.\tGT\t1/1\n",
            "2\n9\n9\n",
            {},
        ),
        (
            "chr1\t100\trs1\ta\tg\t.\tPASS\t.\tGT\t0/1\n"
            "chr1\t300\trs3\tG\tA\t.\tPASS\t.\tGT\t0/1\n",
            "1\n1\n9\n",
            {},
        ),
        (
            "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT:GQ:DP\t0/0:10:50\n"
            "chr1\t300\trs3\tG\tA\t.\tPASS\t.\tGT:GQ:DP\t0/1:99:50\n",
            "9\n1\n9\n",
            {"min_gq": 20},
        ),
        (
            "chr1\t100\trs1\tA\tG\t.\tPASS\t.\tGT:GQ:DP\t0/0:99:3\n"
            "chr1\t300\trs3\tG\tA\t.\tPASS\t.\tGT:GQ:DP\t0/1:99:50\n",
            "9\n1\n9\n",
            {"min_dp": 10},
        ),
    ],
)
def test_cli_vcf_rejected_calls_cannot_be_reference_filled(
    tmp_path, markers, _cached_fastas, records, expected, policy
):
    sequence = list("A" * 500)
    sequence[299] = "G"
    fasta = _copy_cached_fasta(
        _cached_fastas,
        "rejected_hg19_500",
        tmp_path / "hg19.fa",
        ">chr1\n" + "".join(sequence) + "\n",
    )
    records = "".join(
        line.replace("\tGT\t", "\tGT:DP:GQ\t") + ":30:60\n"
        if "\tGT\t" in line
        else line + "\n"
        for line in records.splitlines()
    )
    compressed = fast_bgzip_index_text(
        tmp_path / "input.vcf.gz",
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=500>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tsample\n" + records,
    )
    out = tmp_path / "output"
    args = argparse.Namespace(
        input=compressed,
        ref=str(fasta),
        outdir=str(out),
        threads="1",
        region="chr1:1-400",
        formats="aadr_ho",
        parallel=False,
        ref_vcf_tab=None,
        ploidy_file=None,
        **policy,
    )
    microarray.run(args)
    with zipfile.ZipFile(out / "input_AADR_ho.zip") as zf:
        assert zf.read("input_AADR_ho.geno").decode("utf-8") == expected
    if records.count("chr1\t100\t") == 2:
        working = list(out.glob("AADR_*/AADR_targets_*.tab.gz"))
        assert len(working) == 1
        assert working[0].is_file()
        first_kit = next(out.glob("AADR_*/input_CombinedKit.txt"))
        first_bytes = first_kit.read_bytes()
        args.formats = "aadr_1240k"
        microarray.run(args)
        assert first_kit.read_bytes() == first_bytes
        assert len(list(out.glob("AADR_*/input_CombinedKit.txt"))) == 2
        with zipfile.ZipFile(out / "input_AADR_1240k.zip") as zf:
            assert (
                len(zf.read("input_AADR_1240k.geno").decode("utf-8").splitlines()) == 5
            )
        with zipfile.ZipFile(out / "input_AADR_ho.zip") as zf:
            assert zf.read("input_AADR_ho.geno").decode("utf-8") == expected


@needs_tools("bcftools", "bgzip", "tabix", "samtools")
def test_issue_853_changing_aadr_panels_regenerates_vendor_kits(
    tmp_path, markers, _cached_fastas
):
    """Issue 853: AADR panel sites join the CombinedKit and so can change which
    vendor positions liftover rejects as collisions; a vendor kit made with
    other panels must not be reused."""
    library = tmp_path / "library"
    fasta = _fasta(library / "genomes" / "hg19.fa", _cached_fastas)
    (library / "NCBI36_to_GRCh37.chain.gz").write_bytes(
        gzip.compress(b"chain 1 chr1 600 + 0 600 chr1 600 + 0 600 1\n600\n\n")
    )
    templates = library / "microarray" / "raw_file_templates"
    for part, text in (("head", "# h\n"), ("body", "rs1\t1\t100\n")):
        (templates / part).mkdir(parents=True)
        (templates / part / "23andMe_V3.txt").write_text(text, encoding="utf-8")
    target = install_all_sites(str(library), "hg19", [str(library)])
    vcf = _plain_vcf(tmp_path / "input.vcf")
    outdir = tmp_path / "out"

    def vendor_kit_reused(formats: str) -> bool:
        result = CommandResult(command="microarray")
        with collecting(result):
            fast_run_wgsextract(
                "microarray", "make", "--input", str(vcf), "--ref", str(fasta),
                "--formats", formats, "--outdir", str(outdir),
                "--ref-vcf-tab", target, "--threads", "1",
            )  # fmt: skip
        [kit] = [o for o in result.outputs if o.role == "vendor_kit"]
        return bool(kit.metrics.get("reused"))

    assert not vendor_kit_reused("23andme_v3")
    assert vendor_kit_reused("23andme_v3")
    assert not vendor_kit_reused("23andme_v3,aadr_1240k")


def test_2696_microarray_aadr_reference_files_discovered_for_offline_approval(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.api import MicroarrayMakeParams
    from wgsextract_cli.server.analysis_downloads import analysis_reference_files

    beside = tmp_path / "beside"
    (beside / "aadr").mkdir(parents=True)
    ho_file = beside / "aadr" / aadr_resources.AADR_HO_1240K_FILENAME
    ho_file.write_bytes(b"")
    fasta = beside / "hs37d5.fa"
    fasta.write_text(">1\nACGT\n", encoding="utf-8")

    files = analysis_reference_files(
        MicroarrayMakeParams(
            input=tmp_path / "sample.vcf.gz",
            ref=fasta,
            formats="aadr_1240k",
        )
    )
    assert [path for _, path in files] == [ho_file]
    assert (
        analysis_reference_files(
            MicroarrayMakeParams(
                input=tmp_path / "sample.vcf.gz",
                ref=fasta,
                formats="23andme_v5",
            )
        )
        == []
    )


def test_3155_conflicting_duplicate_ho_marker(tmp_path):
    from scripts.microarray_aadr_markers import build_markers

    panel = tmp_path / "panel.snp"
    ho = tmp_path / "ho.snp"
    panel.write_text("rs1 1 0 10 A C\n")
    ho.write_text("rs1 1 0 10 A G\nrs1 1 0 10 A C\n")
    with pytest.raises(ValueError, match="disagree"):
        build_markers(panel, ho, tmp_path / "output.gz")
