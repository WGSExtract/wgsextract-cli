import errno
import gzip
import logging
import os
import pickle
import shutil
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.api.data import DataCheckParams, DataGetParams
from wgsextract_cli.commands.data_resources.vep import (
    calculate_bsd_sum,
    preprocess_vcf_chr_prefix,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _cache_contents(cache: Path) -> list[str]:
    return sorted(p.name for p in cache.iterdir() if p.suffix != ".guard")


def test_1718_vep_engine_pickled_before_module_move_still_loads() -> None:
    fixture = Path(__file__).with_name("fixtures") / "vep_engine_pre_split.pickle"
    legacy = pickle.loads(fixture.read_text(encoding="ascii").encode("ascii"))
    current = DataGetParams(dataset="vep", engine="ensembl").resolved_engine()
    assert legacy == replace(current, cache_tools=("curl", "tar"))


def test_preprocess_vcf_chr_prefix_keeps_mito_header_and_records_consistent(tmp_path):
    input_vcf = tmp_path / "input.vcf"
    output_vcf = tmp_path / "output.vcf"
    input_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=1000>\n"
        "##contig=<ID=MT,length=16569>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t10\trs1\tA\tG\t.\tPASS\t.\n"
        "MT\t20\trsMT\tC\tT\t.\tPASS\t.\n"
        "chrMT\t30\trsChrMT\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )

    preprocess_vcf_chr_prefix(str(input_vcf), str(output_vcf))

    assert output_vcf.read_text(encoding="utf-8").splitlines() == [
        "##fileformat=VCFv4.2",
        "##contig=<ID=chr1,length=1000>",
        "##contig=<ID=chrM,length=16569>",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
        "chr1\t10\trs1\tA\tG\t.\tPASS\t.",
        "chrM\t20\trsMT\tC\tT\t.\tPASS\t.",
        "chrM\t30\trsChrMT\tG\tA\t.\tPASS\t.",
    ]


def test_preprocess_vcf_chr_prefix_reads_gzip_input(tmp_path):
    input_vcf = tmp_path / "input.vcf.gz"
    output_vcf = tmp_path / "output.vcf"
    with gzip.open(input_vcf, "wt", encoding="utf-8") as f:
        f.write(
            "##contig=<ID=M,length=16569>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "M\t20\trsM\tC\tT\t.\tPASS\t.\n"
        )

    preprocess_vcf_chr_prefix(str(input_vcf), str(output_vcf))

    assert output_vcf.read_text(encoding="utf-8").splitlines() == [
        "##contig=<ID=chrM,length=16569>",
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
        "chrM\t20\trsM\tC\tT\t.\tPASS\t.",
    ]


@needs_tools("bgzip")
@pytest.mark.parametrize("compressed_input", [False, True])
def test_1125_preprocess_vcf_chr_prefix_bgzf_matches_plain(tmp_path, compressed_input):
    from wgsextract_cli.core.bgzf import is_bgzf

    source = tmp_path / ("input.vcf.gz" if compressed_input else "input.vcf")
    data = (
        b"##contig=<ID=1,length=1000>\r\n"
        b"##contig=<ID=MT,length=16569>\r\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\r\n"
        b"1\t10\trs1\tA\tG\t.\tPASS\t.\r\n"
        b"MT\t20\trsMT\tC\tT\t.\tPASS\t.\r\n"
        b"chrMT\t30\trsChrMT\tG\tA\t.\tPASS\t.\r\n"
    )
    source.write_bytes(gzip.compress(data) if compressed_input else data)
    plain, compressed = tmp_path / "plain.vcf", tmp_path / "with_chr.vcf.gz"
    preprocess_vcf_chr_prefix(str(source), str(plain))
    preprocess_vcf_chr_prefix(str(source), str(compressed))

    assert is_bgzf(str(compressed))
    decoded = gzip.decompress(compressed.read_bytes())
    expected = (
        b"##contig=<ID=chr1,length=1000>\n"
        b"##contig=<ID=chrM,length=16569>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        b"chr1\t10\trs1\tA\tG\t.\tPASS\t.\n"
        b"chrM\t20\trsMT\tC\tT\t.\tPASS\t.\n"
        b"chrM\t30\trsChrMT\tG\tA\t.\tPASS\t.\n"
    )
    assert decoded == expected
    assert plain.read_bytes() == expected


@needs_tools("bgzip")
@pytest.mark.parametrize("failure", ["producer", "bgzip", "cancel"])
def test_1125_prefix_failure_reaps_bgzip(tmp_path, monkeypatch, failure):
    from wgsextract_cli.commands.data_resources import vep as resources

    source, output = tmp_path / "in.vcf", tmp_path / "with_chr.vcf.gz"
    source.write_text("1\t10\t.\tA\tG\t.\tPASS\t.\n", encoding="utf-8")
    children = []
    real_popen = resources.popen

    def spawn(cmd, **kwargs):
        if failure == "bgzip":
            cmd = [
                sys.executable,
                "-c",
                "import sys; sys.stdin.buffer.read(); sys.exit(2)",
            ]
        child = real_popen(cmd, **kwargs)
        children.append(child)
        return child

    def fail():
        if failure == "cancel":
            raise KeyboardInterrupt()
        raise WGSExtractError("prefix producer failed")

    monkeypatch.setattr(resources, "popen", spawn)
    if failure != "bgzip":
        monkeypatch.setattr(resources, "checkpoint", fail)
    with pytest.raises(KeyboardInterrupt if failure == "cancel" else WGSExtractError):
        preprocess_vcf_chr_prefix(str(source), str(output))
    assert len(children) == 1
    assert children[0].poll() is not None
    assert children[0].stdin.closed


def test_1125_prefix_bgzip_early_exit_reports_stderr(tmp_path, monkeypatch):
    from wgsextract_cli.commands.data_resources import vep as resources

    source, output = tmp_path / "in.vcf", tmp_path / "with_chr.vcf.gz"
    source.write_text("1\t10\t.\tA\tG\t.\tPASS\t" + "X" * (1024 * 1024) + "\n")
    children = []
    real_popen = resources.popen

    def spawn(cmd, **kwargs):
        child = real_popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('bgzip refused input'); sys.exit(2)",
            ],
            **kwargs,
        )
        children.append(child)
        # Ensure the consumer has exited without reading any of the producer's input.
        child.wait(timeout=10)
        return child

    monkeypatch.setattr(resources, "popen", spawn)
    with pytest.raises(WGSExtractError, match="bgzip refused input") as raised:
        preprocess_vcf_chr_prefix(str(source), str(output))
    # Windows reports a write to the exited consumer as EINVAL, not EPIPE.
    cause = raised.value.__cause__
    assert isinstance(cause, OSError)
    assert cause.errno in (errno.EPIPE, errno.EINVAL)
    assert len(children) == 1
    assert children[0].poll() == 2
    assert children[0].stdin.closed


@pytest.fixture(autouse=True)
def _ensembl_engine(monkeypatch):
    """These are Ensembl VEP's cache commands; vep-rs's are in test_vep_rs."""
    from types import SimpleNamespace

    from tests.vcf_pipeline_helpers import install_cached_build_parser
    from wgsextract_cli.api import _platform_support
    from wgsextract_cli.core.config import settings

    install_cached_build_parser(monkeypatch)
    monkeypatch.setitem(settings, "vep_engine", "ensembl")
    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))


# --- data get vep / data check vep ----------------------------------------------
# The cache downloads for real (download_file, tar) from a local HTTP
# server; only the mirror table is pointed at it.

_CACHE_FILE = "homo_sapiens_vep_116_GRCh38.tar.gz"
_CACHE_PATH = f"release-116/variation/indexed_vep_cache/{_CACHE_FILE}"
_CHECKSUMS_PATH = "release-116/variation/indexed_vep_cache/CHECKSUMS"

needs_curl_tar = needs_tools("tar")


def _cache_tarball(path: Path, chroms=("1", "MT"), version="116_GRCh38") -> bytes:
    """A tar.gz shaped like Ensembl's: homo_sapiens/<version>/{info.txt,<chr>/}."""
    src = path.parent / "tar_src"
    version_dir = src / "homo_sapiens" / version
    version_dir.mkdir(parents=True)
    (version_dir / "info.txt").write_text("species\thomo_sapiens\n", encoding="utf-8")
    for chrom in chroms:
        (version_dir / chrom).mkdir()
        (version_dir / chrom / "1-1000000.gz").write_bytes(b"x")
    with tarfile.open(path, "w:gz") as tar:
        tar.add(src / "homo_sapiens", arcname="homo_sapiens")
    shutil.rmtree(src)
    return path.read_bytes()


@pytest.fixture(scope="module")
def _default_cache_archive(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[bytes, bytes]:
    """Build the default VEP cache tarball and its native BSD sum once per module."""
    tarball = tmp_path_factory.mktemp("ensembl_default") / "served.tar.gz"
    data = _cache_tarball(tarball)
    listing = _checksum_listing(tarball)
    return data, listing


@pytest.fixture
def ensembl(request: pytest.FixtureRequest, _default_cache_archive, monkeypatch):
    """A local Ensembl mirror serving the GRCh38 cache tarball and a CHECKSUMS
    file with its true BSD sum; both mirrors point at it."""
    from wgsextract_cli.commands.data_resources import vep as vr

    data, listing = _default_cache_archive
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    # Keep real native sum/cksum exercised on the primary end-to-end download test
    # (and in the module fixture above); hide cksum/sum from shutil.which on the
    # remaining small-tarball cases so calculate_bsd_sum uses its production
    # pure-Python BSD checksum path without 60+ redundant cksum/sum spawns.
    if request.node.originalname != "test_download_fetches_verifies_and_extracts_cache":
        real_which = shutil.which
        monkeypatch.setattr(
            vr.shutil,
            "which",
            lambda cmd, *a, **kw: (
                None if cmd in {"cksum", "sum"} else real_which(cmd, *a, **kw)
            ),
        )
    with serving(None) as srv:
        srv.files[_CACHE_PATH] = data
        srv.files[_CHECKSUMS_PATH] = listing
        for mirror in vr.VEP_MIRRORS:
            monkeypatch.setitem(vr.VEP_MIRRORS, mirror, srv.base)
        yield srv


def _checksum_listing(tarball: Path) -> bytes:
    total, blocks = calculate_bsd_sum(str(tarball))
    return f"{total:05d} {blocks} {_CACHE_FILE}\n".encode()


@needs_curl_tar
def test_download_fetches_verifies_and_extracts_cache(tmp_path, ensembl):
    cache = tmp_path / "vep_cache"

    result = api.data.get(DataGetParams(dataset="vep", vep_cache=cache, mirror="ebi"))

    version_dir = cache / "homo_sapiens" / "116_GRCh38"
    assert (version_dir / "info.txt").exists()
    assert sorted(p.name for p in version_dir.iterdir()) == ["1", "MT", "info.txt"]
    assert [o.path for o in result.outputs] == [str(version_dir)]
    # The tarball is gone; the manifest is the only thing beside the cache.
    assert _cache_contents(cache) == ["homo_sapiens"]
    assert sorted(p.name for p in version_dir.parent.iterdir()) == [
        "116_GRCh38",
        "manifests",
    ]
    assert (version_dir.parent / "manifests" / "116_GRCh38.manifest.json").is_file()


@needs_curl_tar
def test_download_asks_the_mirror_for_the_release_and_assembly(tmp_path, ensembl):
    ensembl.files["release-110/variation/indexed_vep_cache/CHECKSUMS"] = (
        b"12345 1 mus_musculus_vep_110_GRCh37.tar.gz\n"
    )
    result = api.data.get(
        DataGetParams(dataset="vep",
            vep_cache=tmp_path, species="mus_musculus", assembly="GRCh37",
            vep_version="110",
        ),
        check=False,
    )  # fmt: skip

    assert result.error is not None and "download failed" in result.error.message
    assert (
        "release-110/variation/indexed_vep_cache/mus_musculus_vep_110_GRCh37.tar.gz"
        in result.error.message
    )


@needs_curl_tar
def test_download_keeps_tarball_it_cannot_extract(tmp_path, ensembl):
    served = tmp_path / "served"
    served.write_bytes(b"not a tarball")
    ensembl.files[_CACHE_PATH] = served.read_bytes()
    ensembl.files[_CHECKSUMS_PATH] = _checksum_listing(served)
    served.unlink()

    result = api.data.get(DataGetParams(dataset="vep", vep_cache=tmp_path), check=False)

    assert result.error is not None and "Failed to extract" in result.error.message
    assert _cache_contents(tmp_path) == [_CACHE_FILE]


@needs_curl_tar
def test_download_checksum_mismatch_deletes_tarball(tmp_path, ensembl):
    ensembl.files[_CHECKSUMS_PATH] = f"12345 1 {_CACHE_FILE}\n".encode()

    result = api.data.get(DataGetParams(dataset="vep", vep_cache=tmp_path), check=False)

    assert result.error is not None
    assert "Checksum verification FAILED" in result.error.message
    assert not _cache_contents(tmp_path)


@needs_curl_tar
@pytest.mark.parametrize(
    "checksums",
    [
        f"1 1 other_{_CACHE_FILE}\n".encode(),
        None,
        f"invalid 1 {_CACHE_FILE}\n".encode(),
        f"65536 1 {_CACHE_FILE}\n".encode(),
        f"12345 -1 {_CACHE_FILE}\n".encode(),
    ],
)
def test_1712_download_without_a_usable_checksum_preserves_existing_cache(
    tmp_path, ensembl, checksums
):
    if checksums is None:
        del ensembl.files[_CHECKSUMS_PATH]
    else:
        ensembl.files[_CHECKSUMS_PATH] = checksums
    cache = tmp_path / "c"
    old = _version_dir(cache, ["1", "2"])
    result = api.data.get(DataGetParams(dataset="vep", vep_cache=cache), check=False)

    assert result.error is not None and "VEP checksum" in result.error.message
    assert _CACHE_PATH not in ensembl.get_paths
    assert sorted(p.name for p in old.iterdir()) == ["1", "2", "info.txt"]
    assert _cache_contents(cache) == ["homo_sapiens"]


def _cancel_at(tool: str, token: api.CancelToken):
    def progress(event: api.ProgressEvent) -> None:
        if event.stage == "tool" and f"Running {tool}" in event.message:
            token.cancel()

    return progress


@needs_curl_tar
def test_cancelled_download_removes_the_tarball_and_keeps_the_old_cache(
    tmp_path, ensembl
):
    """Cancelled while unpacking: no tarball, no
    half-unpacked cache, and the release's old cache untouched."""
    old = _version_dir(tmp_path, ["1", "2"])
    token = api.CancelToken()

    result = api.data.get(
        DataGetParams(dataset="vep", vep_cache=tmp_path),
        progress=_cancel_at("tar", token),
        cancel=token,
        check=False,
    )

    assert result.status == "cancelled"
    assert _cache_contents(tmp_path) == ["homo_sapiens"]
    assert sorted(p.name for p in old.iterdir()) == ["1", "2", "info.txt"]


@needs_curl_tar
def test_download_replaces_the_release_old_cache(tmp_path, ensembl):
    old = _version_dir(tmp_path, ["1", "2"])
    other = _version_dir(tmp_path, ["1"], version="115_GRCh38")

    api.data.get(DataGetParams(dataset="vep", vep_cache=tmp_path))

    assert sorted(p.name for p in old.iterdir()) == ["1", "MT", "info.txt"]
    assert sorted(p.name for p in other.iterdir()) == ["1", "info.txt"]


@needs_curl_tar
def test_download_expands_a_home_relative_cache(tmp_path, monkeypatch, ensembl):
    monkeypatch.chdir(tmp_path)
    api.data.get(DataGetParams(dataset="vep", vep_cache=Path("~/vc")))

    assert (Path.home() / "vc" / "homo_sapiens" / "116_GRCh38").is_dir()
    assert not (tmp_path / "~").exists()


@needs_curl_tar
def test_download_defaults_to_reference_library_then_home(tmp_path, ensembl):
    lib = tmp_path / "lib"
    lib.mkdir()
    run_wgsextract("data", "get", "vep", "--ref", str(lib))
    assert (lib / "vep" / "homo_sapiens" / "116_GRCh38").is_dir()

    run_wgsextract("data", "get", "vep")
    assert (Path.home() / ".vep" / "homo_sapiens" / "116_GRCh38").is_dir()


@needs_curl_tar
def test_download_honours_configured_cache_directory(tmp_path, ensembl):
    from wgsextract_cli.core.config import settings

    configured = tmp_path / "configured"
    settings["vep_cache_directory"] = str(configured)

    run_wgsextract("data", "get", "vep")

    assert (configured / "homo_sapiens" / "116_GRCh38").is_dir()


@needs_curl_tar
def test_download_defaults_to_the_configured_fasta_library(tmp_path, ensembl):
    # PR #498 review: the API used ~/.vep where the CLI used reference_fasta's
    # library.
    from wgsextract_cli.core.config import settings

    genomes = tmp_path / "lib" / "genomes"
    genomes.mkdir(parents=True)
    (genomes / "hg38.fa").write_text(">chr1\nA\n", encoding="utf-8")
    settings["reference_fasta"] = str(genomes / "hg38.fa")

    api.data.get(DataGetParams(dataset="vep"))

    assert (tmp_path / "lib" / "vep" / "homo_sapiens" / "116_GRCh38").is_dir()
    assert not (Path.home() / ".vep").exists()


class _CancelOnGet(dict):
    """The mirror's files; serving ``path`` cancels ``token``."""

    def __init__(self, files, path, token):
        super().__init__(files)
        self.path, self.token = path, token

    def get(self, key, default=None):
        if key == self.path:
            self.token.cancel()
        return super().get(key, default)


@needs_curl_tar
def test_download_cancelled_while_fetching_leaves_no_tarball(tmp_path, ensembl):
    # PR #498 review: a cancel during the download skipped the cleanup.
    old = _version_dir(tmp_path, ["1", "2"])
    token = api.CancelToken()
    ensembl.files = _CancelOnGet(ensembl.files, _CACHE_PATH, token)

    result = api.data.get(
        DataGetParams(dataset="vep", vep_cache=tmp_path), cancel=token, check=False
    )

    assert result.status == "cancelled"
    assert not (tmp_path / _CACHE_FILE).exists()
    assert sorted(p.name for p in old.iterdir()) == ["1", "2", "info.txt"]


@needs_curl_tar
@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a folder whose entries can't be moved",
)
def test_download_that_fails_partway_puts_the_old_cache_back(tmp_path, ensembl):
    # PR #498 review: the old release was deleted before the new one was in
    # place, so a failure part-way lost it.
    served = tmp_path / "served.tar.gz"
    _cache_tarball(served)
    src = tmp_path / "src"
    with tarfile.open(served) as tar:
        tar.extractall(src, filter="data")
    shutil.copytree(src / "homo_sapiens", src / "zz_species")
    with tarfile.open(served, "w:gz") as tar:
        for top in ("homo_sapiens", "zz_species"):
            tar.add(src / top, arcname=top)
    ensembl.files[_CACHE_PATH] = served.read_bytes()
    ensembl.files[_CHECKSUMS_PATH] = _checksum_listing(served)
    cache = tmp_path / "cache"
    old = _version_dir(cache, ["1", "2"])
    locked = _version_dir(cache, ["1"], species="zz_species").parent
    locked.chmod(0o555)  # its old release can't be moved aside
    try:
        result = api.data.get(
            DataGetParams(dataset="vep", vep_cache=cache), check=False
        )
    finally:
        locked.chmod(0o755)

    assert result.status == "failed"
    assert sorted(p.name for p in old.iterdir()) == ["1", "2", "info.txt"]
    assert _cache_contents(cache) == sorted([_CACHE_FILE, "homo_sapiens", "zz_species"])


@needs_curl_tar
def test_a_server_download_refuses_a_cache_link_leading_elsewhere(tmp_path, ensembl):
    # PR #498 review: the guard checks the cache folder, not a link in it.
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.server.path_guard import PathGuard

    cache, outside = tmp_path / "cache", tmp_path / "outside"
    cache.mkdir()
    outside.mkdir()
    try:
        (cache / "homo_sapiens").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symbolic links need privileges here")

    with read_scope.limited_to(PathGuard([cache]).allows):
        result = api.data.get(
            DataGetParams(dataset="vep", vep_cache=cache), check=False
        )

    assert result.error is not None and "leads outside" in result.error.message
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    "field", [{"species": "../../evil"}, {"vep_version": "116/../../x"}]
)
def test_a_species_or_release_cannot_leave_the_cache(tmp_path, field):
    with pytest.raises(UsageError, match="Invalid"):
        DataGetParams(dataset="vep", vep_cache=tmp_path, **field)
    with pytest.raises(UsageError, match="Invalid"):
        DataCheckParams(dataset="vep", vep_cache=tmp_path, **field)


def _version_dir(
    cache: Path,
    chroms,
    info: bool = True,
    version: str = "116_GRCh38",
    species: str = "homo_sapiens",
) -> Path:
    version_dir = cache / species / version
    version_dir.mkdir(parents=True)
    if info:
        (version_dir / "info.txt").write_text("", encoding="utf-8")
    for chrom in chroms:
        (version_dir / chrom).mkdir()
    return version_dir


def test_verify_complete_cache(tmp_path, caplog):
    chroms = [str(c) for c in range(1, 23)] + ["X", "Y", "MT"]
    _version_dir(tmp_path, chroms)
    caplog.set_level(logging.INFO)

    run_wgsextract("data", "check", "vep", "--vep-cache", str(tmp_path))

    assert "Found info.txt" in caplog.text
    assert "All primary chromosomal directories" in caplog.text
    assert "Missing" not in caplog.text


def test_verify_warns_about_missing_chromosomes(tmp_path):
    _version_dir(tmp_path, [str(c) for c in range(1, 22)] + ["X"])

    result = api.data.check(DataCheckParams(dataset="vep", vep_cache=tmp_path))

    assert result.metrics["missing_chromosomes"] == 3
    assert [(w.code, w.details) for w in result.warnings] == [
        ("chromosomes_missing", {"chromosomes": "22,Y,MT"})
    ]


def test_verify_reads_the_reference_library_cache(tmp_path):
    lib = tmp_path / "lib"
    (lib / "genomes").mkdir(parents=True)
    _version_dir(lib / "vep", ["1"])

    result = api.data.check(DataCheckParams(dataset="vep", ref=lib))

    assert result.metrics["missing_chromosomes"] == 24


@pytest.mark.parametrize(("chroms", "info"), [(["1"], False), ([], True)])
def test_verify_fails_an_unusable_cache(tmp_path, chroms, info):
    _version_dir(tmp_path, chroms, info=info)
    with pytest.raises(WGSExtractError, match="incomplete; download it again"):
        run_wgsextract("data", "check", "vep", "--vep-cache", str(tmp_path))


def test_verify_missing_version_fails(tmp_path):
    _version_dir(tmp_path, ["1"])
    with pytest.raises(WGSExtractError, match=r"not found: .*115_GRCh37"):
        run_wgsextract(
            "data", "check", "vep", "--vep-cache", str(tmp_path),
            "--vep-version", "115", "--assembly", "GRCh37",
        )  # fmt: skip


@pytest.mark.parametrize(
    ("module_name", "runner", "params_type"),
    [
        (
            "wgsextract_cli.commands.data_resources.vep",
            "run_vep_download",
            api.DataGetParams,
        ),
        (
            "wgsextract_cli.commands.data_resources.vep",
            "run_vep_verify",
            api.DataCheckParams,
        ),
        (
            "wgsextract_cli.commands.data_resources.vep",
            "run_vep_delete",
            api.DataRemoveParams,
        ),
        (
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "build_vep_rs_cache",
            api.DataGetParams,
        ),
        (
            "wgsextract_cli.commands.data_resources.vep_rs_cache",
            "verify_vep_rs_cache",
            api.DataCheckParams,
        ),
    ],
)
def test_2836_vep_data_resource_runners_retain_runtime_annotations(
    module_name: str, runner: str, params_type: type
) -> None:
    from typing import get_type_hints

    from wgsextract_cli.commands.data_resources import vep, vep_rs_cache

    modules = {
        "wgsextract_cli.commands.data_resources.vep": vep,
        "wgsextract_cli.commands.data_resources.vep_rs_cache": vep_rs_cache,
    }
    function = getattr(modules[module_name], runner)
    assert get_type_hints(function)["params"] is params_type
