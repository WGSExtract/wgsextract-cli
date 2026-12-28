"""`data get acmg-data`: the sources of `health acmg` and the
Ensembl GFF3, fetched from a local server standing in for their publishers
(the network is the boundary), checked, and built into fastVEP databases by
the real fastVEP and bcftools. The sources are the one-gene fixtures of
tests/test_vcf_acmg.py on chromosome 1; gnomAD's is in the joint release's
shape. Skipped without fastVEP (`pixi install -e fastvep`)."""

import _thread
import atexit
import base64
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import zipfile
from collections.abc import Sequence
from contextlib import nullcontext
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.acmg_test_helpers import copy_built_acmg_library, put_fastvep_on_path
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, needs_tools
from tests.http_server import RangeServer, serving
from tests.tool_version_cache import (
    install_tool_version_cache,
)
from tests.tool_version_cache import (
    reuse_tool_versions as reuse_tool_versions,
)
from tests.vcf_pipeline_helpers import fast_bgzip_bytes, fast_bgzip_index_text
from wgsextract_cli import api
from wgsextract_cli.api.data import DataGetParams
from wgsextract_cli.api.health import HealthAcmgParams
from wgsextract_cli.api.ref import RefStatusParams
from wgsextract_cli.core import (
    _acmg_data_build,
    _acmg_data_plan,
    _acmg_data_tools,
    acmg_data,
)
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import UsageError, WGSExtractError

FIXTURES = Path(__file__).parent / "fixtures" / "acmg"
GENE = Path(__file__).parent / "fixtures" / "vep_rs"
needs_fastvep = needs_tools("fastvep")
pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

GNOMAD = (FIXTURES / "gnomad_joint.vcf").read_text(encoding="utf-8")
# A one-base deletion in the AAAAAA at 1669-1674, written right-shifted:
# gnomAD has it left-aligned, at 1668.
SHIFTED_DELETION = "1\t1673\t.\tAA\tA\t50\tPASS\t.\tGT\t0/1\n"
CLINGEN = (
    '"CLINGEN GENE DISEASE VALIDITY CURATIONS","","","","","",""\n'
    '"FILE CREATED: 2026-11-16","","","","","",""\n'
    '"GENE SYMBOL","GENE ID (HGNC)","DISEASE LABEL","DISEASE ID (MONDO)","MOI",'
    '"SOP","CLASSIFICATION"\n'
    '"+++","+++","+++","+++","+++","+++","+++"\n'
    '"TINY1","HGNC:1","Tiny syndrome","MONDO:0000001","AD","SOP10","Definitive"\n'
)
GFF3 = "Homo_sapiens.GRCh38.116.gff3.gz"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _bgzf(plain: Path) -> Path:
    out = plain.with_name(plain.name + ".gz")
    fast_bgzip_bytes(out, plain.read_bytes())
    return out


def _bgzf_indexed(path: Path, text: str) -> Path:
    return Path(fast_bgzip_index_text(path, text))


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _bsd_sum(data: bytes) -> str:
    """What Ensembl's CHECKSUMS lists: `sum`'s checksum and 1 KB blocks."""
    checksum = 0
    for byte in data:
        checksum = (((checksum >> 1) | ((checksum & 1) << 15)) + byte) & 0xFFFF
    return f"{checksum:05d} {-(-len(data) // 1024)}"


def _goog_hash(data: bytes) -> dict[str, str]:
    md5 = base64.b64encode(hashlib.md5(data).digest()).decode()
    return {"x-goog-hash": f"crc32c=AAAAAA==, md5={md5}"}


def _revel_zip() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        info = zipfile.ZipInfo(
            "revel_with_transcript_ids", date_time=(2026, 1, 1, 0, 0, 0)
        )
        archive.writestr(
            info,
            (FIXTURES / "revel.csv").read_text(encoding="utf-8"),
        )
    return out.getvalue()


@pytest.fixture(autouse=True)
def _fastvep_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    put_fastvep_on_path(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    # Replace only `_acmg_data_tools`'s local `time` binding so stdlib
    # `time.sleep` (used by `process_registry` polling) stays untouched.
    monkeypatch.setattr(
        _acmg_data_tools, "time", SimpleNamespace(sleep=lambda _seconds: None)
    )


@cache
def _base_publisher_data() -> tuple[dict[str, bytes], dict[str, dict[str, str]]]:
    """Immutable publisher payloads and headers, built once per worker."""
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        gff3 = gzip.compress((GENE / "genes.gff3").read_bytes(), mtime=0)
        clinvar = gzip.compress((FIXTURES / "clinvar.vcf").read_bytes(), mtime=0)
        summary = gzip.compress(
            (FIXTURES / "variant_summary.txt").read_bytes(), mtime=0
        )
        constraint = (FIXTURES / "constraint.tsv").read_bytes()
        phylop = gzip.compress((FIXTURES / "phylop.wigFix").read_bytes(), mtime=0)
        gnomad_vcf = _bgzf_indexed(root / "gnomad.vcf.gz", GNOMAD)
        gnomad = gnomad_vcf.read_bytes()
        spliceai = _spliceai(root / "served")
        files = {
            f"ensembl/{GFF3}": gff3,
            "ensembl/CHECKSUMS": f"{_bsd_sum(gff3)} {GFF3}\n".encode(),
            "clinvar.vcf.gz": clinvar,
            "clinvar.vcf.gz.md5": f"{_md5(clinvar)}  /pub/clinvar_20261108.vcf.gz\n".encode(),
            "variant_summary.txt.gz": summary,
            "variant_summary.txt.gz.md5": f"{_md5(summary)}  variant_summary.txt.gz\n".encode(),
            "constraint.tsv": constraint,
            "clingen.csv": CLINGEN.encode(),
            "revel.zip": _revel_zip(),
            "phylop/chr1.phyloP100way.wigFix.gz": phylop,
            "phylop/md5sum.txt": f"{_md5(phylop)}  chr1.phyloP100way.wigFix.gz\n".encode(),
            "gnomad/chr1.vcf.bgz": gnomad,
            "gnomad/chr1.vcf.bgz.tbi": Path(f"{gnomad_vcf}.tbi").read_bytes(),
            "spliceai.vcf.gz": spliceai.read_bytes(),
            "spliceai.vcf.gz.tbi": Path(f"{spliceai}.tbi").read_bytes(),
            "rmsk.txt.gz": gzip.compress((FIXTURES / "rmsk.txt").read_bytes(), mtime=0),
            "lcr.txt": (FIXTURES / "lcr.txt").read_bytes(),
            "segdup.bed": (FIXTURES / "segdup.bed").read_bytes(),
        }
        headers = {
            "constraint.tsv": _goog_hash(constraint),
            "gnomad/chr1.vcf.bgz": _goog_hash(gnomad),
        }
        return files, headers


@cache
def _base_input_vcf() -> tuple[bytes, bytes]:
    """Bgzipped + tabix-indexed default in_vep.vcf bytes, built once per worker."""
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        vcf = _bgzf_indexed(
            root / "in_vep.vcf.gz",
            (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8"),
        )
        return vcf.read_bytes(), Path(f"{vcf}.tbi").read_bytes()


_PUBLISHER_ATTRS = {
    "ENSEMBL": "ensembl/",
    "CLINVAR_URL": "clinvar.vcf.gz",
    "VARIANT_SUMMARY_URL": "variant_summary.txt.gz",
    "CONSTRAINT_URL": "constraint.tsv",
    "CLINGEN_URL": "clingen.csv",
    "REVEL_URL": "revel.zip",
    "PHYLOP_DIR": "phylop/",
    "GNOMAD_URL": "gnomad/{chrom}.vcf.bgz",
    "SPLICEAI_URL": "spliceai.vcf.gz",
    "REPEATMASKER_URL": "rmsk.txt.gz",
    "LCR_URL": "lcr.txt",
    "SEGDUP_URL": "segdup.bed",
}


def _reset_publishers_server(server: RangeServer) -> None:
    """Drain and reset every mutable field on the module-scoped RangeServer."""
    server.drain()
    base_files, base_headers = _base_publisher_data()
    server.data = None
    server.files = dict(base_files)
    server.drops = 0
    server.drop_paths.clear()
    server.drop_starts.clear()
    server.ignore_ranges = False
    server.get_status = None
    server.head_status = None
    server.bare_416 = False
    server.statuses.clear()
    server.redirects.clear()
    server.get_errors.clear()
    server.etags = True
    server.dates = False
    server.ignore_if_range = False
    server.keep_alive = False
    server.close_delimited_ranges = False
    server.weak_etags = False
    server.fixed_date = None
    server.delays.clear()
    server.body_pauses.clear()
    server.body_pause_timeout = 10
    server.body_disconnects.clear()
    server.resume_body_paths.clear()
    server.body_chunk_delay = 0.0
    server.headers = dict(base_headers)
    server.transform_get = None
    server.requests.clear()
    server.raw_requests.clear()
    server.client_ports.clear()
    server.get_paths.clear()
    server.paths.clear()
    server.prefix = f"/{secrets.token_hex(8)}/"
    server.base = f"http://127.0.0.1:{server.httpd.server_port}{server.prefix[:-1]}"
    server.url = server.url_for("hs38.fa.gz")


_SHARED_PUBLISHERS_SERVER: RangeServer | None = None


def _shared_publishers_server() -> RangeServer:
    """Return one reusable local HTTP RangeServer per worker so tests avoid
    per-test socketserver shutdown waits and external modules importing
    ``publishers`` alone need no extra fixture."""
    global _SHARED_PUBLISHERS_SERVER
    if _SHARED_PUBLISHERS_SERVER is None:
        server = RangeServer(None, {})
        atexit.register(server.close)
        _SHARED_PUBLISHERS_SERVER = server
    return _SHARED_PUBLISHERS_SERVER


@pytest.fixture
def publishers(monkeypatch):
    """Every source as its publisher serves it, with the checksum each
    publishes; the module's URLs point there."""
    server = _shared_publishers_server()
    _reset_publishers_server(server)
    for name, path in _PUBLISHER_ATTRS.items():
        monkeypatch.setattr(_acmg_data_plan, name, server.url_for(path))
    try:
        yield server
    finally:
        server.drain()


def _spliceai(folder: Path) -> Path:
    """The fixture SpliceAI VCF, GRCh38 by its header, bgzipped and indexed."""
    folder.mkdir(exist_ok=True)
    text = (FIXTURES / "spliceai.vcf").read_text(encoding="utf-8")
    text = text.replace("##INFO", "##contig=<ID=1,length=248956422>\n##INFO", 1)
    return _bgzf_indexed(folder / "spliceai.vcf.gz", text)


def _write_cached_spliceai(folder: Path) -> Path:
    folder.mkdir(exist_ok=True)
    base_files, _ = _base_publisher_data()
    spliceai = folder / "spliceai.vcf.gz"
    spliceai.write_bytes(base_files["spliceai.vcf.gz"])
    Path(f"{spliceai}.tbi").write_bytes(base_files["spliceai.vcf.gz.tbi"])
    return spliceai


@pytest.fixture
def library(tmp_path):
    """A library holding the one-gene genome, and a GRCh38 SpliceAI VCF."""
    lib = tmp_path / "lib"
    (lib / "genomes").mkdir(parents=True)
    shutil.copy(GENE / "genome.fa", lib / "genomes" / "genome.fa")
    return lib, _write_cached_spliceai(tmp_path)


def _rewrite_json_strings(value: Any, replacements: Sequence[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        for old, new in replacements:
            if old:
                value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_rewrite_json_strings(item, replacements) for item in value]
    if isinstance(value, dict):
        return {k: _rewrite_json_strings(v, replacements) for k, v in value.items()}
    return value


def _build_library_template(
    root: Path,
    server: RangeServer | None = None,
    *,
    site_data: str = "library",
    use_spliceai_file: bool = True,
) -> tuple[Path, Path | None, str]:
    """Build a reusable read-only ACMG library template once per pytest run."""
    lib = root / "lib"
    (lib / "genomes").mkdir(parents=True)
    shutil.copy(GENE / "genome.fa", lib / "genomes" / "genome.fa")
    spliceai = _write_cached_spliceai(root) if use_spliceai_file else None
    server_ctx = nullcontext(server) if server is not None else serving(None, {})
    with server_ctx as active_server, pytest.MonkeyPatch.context() as mp:
        _reset_publishers_server(active_server)
        put_fastvep_on_path(mp)
        install_tool_version_cache(mp)
        install_fast_htslib_queries(mp)
        for name, path in _PUBLISHER_ATTRS.items():
            mp.setattr(_acmg_data_plan, name, active_server.url_for(path))
        api.data.get(
            DataGetParams(
                dataset="acmg-data",
                ref=lib,
                chromosomes="chr1",
                spliceai_file=spliceai,
                threads=2,
                site_data=site_data,
            )
        )
        active_server.drain()
        return lib, spliceai, active_server.url_for("")


@pytest.fixture(scope="module")
def _full_library_template(tmp_path_factory: pytest.TempPathFactory):
    server = _shared_publishers_server()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        shared = tmp_path_factory.getbasetemp().parent / "_acmg_full_lib_tpl"
        meta = shared / "meta.json"
        if not meta.is_file():
            with build_lock(str(shared) + ".lock"):
                if not meta.is_file():
                    staging = shared.with_name(shared.name + ".staging")
                    rebased = shared.with_name(shared.name + ".rebased")
                    shutil.rmtree(staging, ignore_errors=True)
                    shutil.rmtree(rebased, ignore_errors=True)
                    shutil.rmtree(shared, ignore_errors=True)
                    staging.mkdir(parents=True)
                    try:
                        _, _, url = _build_library_template(
                            staging, server, site_data="library"
                        )
                        # Rebase recorded paths from staging -> shared before atomic rename.
                        rebased.mkdir(parents=True)
                        rebased_spliceai = _write_cached_spliceai(rebased)
                        copy_built_acmg_library(
                            staging / "lib",
                            staging / "spliceai.vcf.gz",
                            rebased / "lib",
                            rebased_spliceai,
                            template_url=url,
                            dest_url=url,
                        )
                        # Rewrite decoded JSON values (not raw text) so Windows
                        # escaped backslashes are always rebased cleanly.
                        manifest_path = (
                            rebased
                            / "lib"
                            / "downloads"
                            / "acmg"
                            / "sa"
                            / "acmg_data.json"
                        )
                        loaded_manifest = json.loads(
                            manifest_path.read_text(encoding="utf-8")
                        )
                        rewritten_manifest = _rewrite_json_strings(
                            loaded_manifest,
                            (
                                (str(rebased.resolve()), str(shared.resolve())),
                                (str(rebased), str(shared)),
                            ),
                        )
                        manifest_path.write_text(
                            json.dumps(rewritten_manifest, indent=1),
                            encoding="utf-8",
                        )
                        (rebased / "meta.json").write_text(
                            json.dumps({"url": url}), encoding="utf-8"
                        )
                        rebased.rename(shared)
                    finally:
                        shutil.rmtree(staging, ignore_errors=True)
                        shutil.rmtree(rebased, ignore_errors=True)
        loaded = json.loads(meta.read_text(encoding="utf-8"))
        return shared / "lib", shared / "spliceai.vcf.gz", loaded["url"]
    return _build_library_template(
        tmp_path_factory.mktemp("acmg-full-lib"),
        server,
        site_data="library",
    )


def _seed_library(
    template: tuple[Path, Path | None, str],
    library: tuple[Path, Path],
    publishers: RangeServer,
    *,
    drop_sources: tuple[str, ...] = (),
    drop_databases: tuple[str, ...] = (),
    drop_gff3: bool = False,
) -> None:
    """Copy a pre-built library template into ``library`` and remove only the
    sources/databases a test wants ``data get acmg-data`` to rebuild or fail on."""
    lib, spliceai = library
    tpl_lib, tpl_spliceai, tpl_url = template
    copy_built_acmg_library(
        tpl_lib,
        tpl_spliceai,
        lib,
        spliceai,
        template_url=tpl_url,
        dest_url=publishers.url_for(""),
    )
    if not (drop_sources or drop_databases or drop_gff3):
        return
    manifest = _manifest(library)
    if drop_gff3:
        manifest.pop("gff3", None)
    for key in drop_sources:
        source = manifest.get("sources", {}).pop(key, None)
        if isinstance(source, dict):
            for meta in source.get("files", {}).values():
                file_path = meta.get("file") if isinstance(meta, dict) else None
                if isinstance(file_path, str):
                    target = Path(file_path)
                    if target.is_relative_to(lib):
                        target.unlink(missing_ok=True)
                        Path(f"{file_path}.download.json").unlink(missing_ok=True)
    for db_name in drop_databases:
        entry = manifest.get("databases", {}).pop(db_name, None)
        if isinstance(entry, dict):
            for fname in entry.get("files", ()):
                (_sa(library) / fname).unlink(missing_ok=True)
        for path in _sa(library).glob(f"{db_name}.*"):
            path.unlink()
    (_sa(library) / "acmg_data.json").write_text(json.dumps(manifest), encoding="utf-8")


def _params(library, **extra) -> DataGetParams:
    lib, spliceai = library
    return DataGetParams(
        **{
            "dataset": "acmg-data",
            "ref": lib,
            "chromosomes": "chr1",
            "spliceai_file": spliceai,
            "threads": 2,
        }
        | extra
    )


def _sa(library) -> Path:
    return library[0] / "downloads" / "acmg" / "sa"


def _manifest(library) -> dict:
    return json.loads((_sa(library) / "acmg_data.json").read_text(encoding="utf-8"))


def _gets(server: RangeServer) -> int:
    return sum(method == "GET" for method, _ in server.requests)


def _acmg(vcf: Path) -> dict[int, dict[str, str]]:
    """Each record's ACMG_* INFO values, by position."""
    out = {}
    with gzip.open(vcf, "rt", encoding="utf-8") as f:
        for line in f:
            if not line.startswith("#"):
                cols = line.split("\t")
                info = dict(kv.partition("=")[::2] for kv in cols[7].split(";"))
                out[int(cols[1])] = {
                    k: v for k, v in info.items() if k.startswith("ACMG")
                }
    return out


def _classes(vcf: Path) -> dict[int, str]:
    out = {}
    with gzip.open(vcf, "rt", encoding="utf-8") as f:
        for line in f:
            if not line.startswith("#"):
                info = dict(
                    kv.partition("=")[::2] for kv in line.split("\t")[7].split(";")
                )
                out[int(line.split("\t")[1])] = info.get("ACMG_CLASS", "")
    return out


@pytest.fixture(scope="module")
def _per_run_no_spliceai_template(
    tmp_path_factory: pytest.TempPathFactory,
    _full_library_template: tuple[Path, Path | None, str],
):
    server = _shared_publishers_server()
    root = tmp_path_factory.mktemp("acmg-per-run-no-sa")
    lib = root / "lib"
    _reset_publishers_server(server)
    with pytest.MonkeyPatch.context() as mp:
        put_fastvep_on_path(mp)
        install_tool_version_cache(mp)
        install_fast_htslib_queries(mp)
        for name, path in _PUBLISHER_ATTRS.items():
            mp.setattr(_acmg_data_plan, name, server.url_for(path))
        _seed_library(
            _full_library_template,
            (lib, root / "unused_spliceai.vcf.gz"),
            server,
            drop_sources=("gnomad", "spliceai"),
            drop_databases=("gnomad_chr1", "spliceai_chr1"),
        )
        manifest = _manifest((lib, root / "unused_spliceai.vcf.gz"))
        manifest.pop("spliceai_file", None)
        (_sa((lib, root / "unused_spliceai.vcf.gz")) / "acmg_data.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        api.data.get(
            DataGetParams(
                dataset="acmg-data",
                ref=lib,
                chromosomes="chr1",
                spliceai_file=None,
                threads=2,
                site_data="per-run",
            )
        )
        server.drain()
        return lib, None, server.url_for("")


def test_gnomad_resume_rejects_an_earlier_range(publishers, tmp_path):
    path = "gnomad/chr1.vcf.bgz"
    size = len(publishers.files[path])
    publishers.drop_paths = {path}
    publishers.headers[path] = {
        "Content-Range": f"bytes 0-{size - size // 2 - 1}/{size}"
    }
    dest = tmp_path / "reduced.vcf.gz"

    with pytest.raises(WGSExtractError, match="Content-Range"):
        _acmg_data_tools.stream_reduced(publishers.url_for(path), size, dest, None)
    assert not dest.exists()


@needs_fastvep
def test_builds_every_database_vcf_acmg_then_finds_in_the_library(
    publishers, library, tmp_path
):
    lib, _ = library
    # A connection cut half-way through gnomAD's stream resumes where it stopped.
    publishers.drop_paths = {"gnomad/chr1.vcf.bgz"}

    result = api.data.get(_params(library))

    manifest = _manifest(library)
    built = {e["source"] for e in manifest["databases"].values()}
    assert built == {s.key for s in acmg_data.SOURCES}
    clinvar = manifest["sources"]["clinvar"]
    assert clinvar["release"] == "20261108"
    assert clinvar["files"]["clinvar_20261108.vcf.gz"]["verified"].startswith("MD5 ")
    assert manifest["gff3"]["verified"].startswith("Ensembl CHECKSUMS")
    gnomad = manifest["sources"]["gnomad"]["files"]["chr1.vcf.bgz"]
    assert gnomad["verified"] == f"MD5 {gnomad['md5']}"
    assert "acmg_data_terms" in {w.code for w in result.warnings}
    assert {"acmg_data.json", GFF3} <= {Path(o.path).name for o in result.outputs}
    assert not (_sa(library) / ".building").exists()
    status = api.ref.status(RefStatusParams(ref=lib)).details["acmgData"]
    assert status["installed"] and status["chromosomes"] == ["chr1"]
    assert status["repeatMasker"]
    assert status["gnomadRegionTracks"] == ["lcr", "segdup"]
    assert status["gnomadRegionFlagChromosomes"] == ["chr1"]

    # health acmg reads the library's databases and GFF3 without being told.
    vcf = _input(tmp_path)
    api.health.acmg(
        HealthAcmgParams(
            research_acmg=True,
            input=vcf,
            ref=lib / "genomes" / "genome.fa",
            outdir=tmp_path / "out",
        )
    )
    classes = _classes(tmp_path / "out" / "acmg_annotated.vcf.gz")
    assert classes[1017] == "LP"  # a null variant in a constrained, curated gene
    assert classes[1150] == "B"  # gnomAD joint AF 0.3, kept by the reduction: BA1
    summary = json.loads(
        (tmp_path / "out" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["databases"]["sources"]["clinvar"]["release"] == "20261108"


@needs_fastvep
def test_a_download_that_fails_its_published_md5_is_removed(
    publishers, library, _full_library_template
):
    _seed_library(
        _full_library_template,
        library,
        publishers,
        drop_sources=("clinvar",),
        drop_databases=("clinvar",),
    )
    publishers.files["clinvar.vcf.gz.md5"] = b"0" * 32 + b"  clinvar_20261108.vcf.gz\n"

    with pytest.raises(api.CommandFailed, match="clinvar:.*MD5"):
        api.data.get(_params(library))

    assert not list((library[0] / "downloads" / "acmg" / "sources").glob("clinvar*"))
    assert "clinvar" not in _manifest(library)["databases"]


def test_dry_run_shows_terms_and_sizes_and_writes_nothing(publishers, library):
    result = api.data.get(_params(library, dry_run=True))

    assert not (library[0] / "downloads" / "acmg").exists()
    assert _gets(publishers) == 0
    assert result.details["needed_bytes"] > 0
    assert {"repeatmasker", "lcr", "segdup"} <= {
        step["name"] for step in result.details["to_build"]
    }
    assert "non-commercial" in result.text and "Illumina" in result.text


@needs_fastvep
def test_too_little_free_space_is_refused_before_any_download(
    publishers, library, monkeypatch
):
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda path: SimpleNamespace(total=1, used=0, free=1),
    )

    with pytest.raises(api.CommandFailed, match="needs about .* free"):
        api.data.get(_params(library))
    assert _gets(publishers) == 0


@needs_fastvep
def test_a_spliceai_vcf_of_another_assembly_is_refused(
    publishers, library, tmp_path, _full_library_template
):
    _seed_library(
        _full_library_template,
        library,
        publishers,
        drop_sources=("spliceai",),
        drop_databases=("spliceai_chr1",),
    )
    text = (FIXTURES / "spliceai.vcf").read_text(encoding="utf-8")
    text = text.replace("##INFO", "##contig=<ID=1,length=249250621>\n##INFO", 1)
    grch37 = _bgzf_indexed(tmp_path / "grch37.vcf.gz", text)

    with pytest.raises(api.CommandFailed, match="spliceai:.*hg19"):
        api.data.get(_params((library[0], grch37)))
    assert not any(n.startswith("spliceai") for n in _manifest(library)["databases"])


@pytest.mark.parametrize("chromosomes", ["chrM", "chr23", "1-25"])
def test_chromosomes_other_than_1_to_22_x_and_y_are_refused(chromosomes, tmp_path):
    with pytest.raises(UsageError, match="chr1-22"):
        DataGetParams(dataset="acmg-data", ref=tmp_path, chromosomes=chromosomes)


@pytest.mark.parametrize("chromosomes", ["22-1", "1-1000000000", "chr5-3"])
def test_a_descending_or_enormous_range_is_refused_before_it_is_expanded(
    chromosomes, tmp_path
):
    """#1010 review: 1-1000000000 built a billion names before it was checked
    (in a server's request handler), and 22-1 chose no chromosome at all,
    leaving every per-chromosome database unbuilt without a word."""
    with pytest.raises(UsageError, match="runs upwards within chr1-22"):
        DataGetParams(dataset="acmg-data", ref=tmp_path, chromosomes=chromosomes)


@needs_fastvep
def test_files_an_interrupted_run_left_are_checked_and_recorded_again(
    publishers, library, _full_library_template
):
    """#629 review: a GFF3 downloaded but not yet recorded stayed unrecorded
    (so health acmg never found it), and a REVEL zip deleted after it was recorded
    was never fetched again."""
    lib, spliceai = library
    tpl_lib, tpl_spliceai, tpl_url = _full_library_template
    copy_built_acmg_library(
        tpl_lib,
        tpl_spliceai,
        lib,
        spliceai,
        template_url=tpl_url,
        dest_url=publishers.url_for(""),
    )
    manifest = _manifest(library)
    del manifest["gff3"]
    (_sa(library) / "acmg_data.json").write_text(json.dumps(manifest), encoding="utf-8")
    (lib / "downloads" / "acmg" / "sources" / "revel.zip").unlink()
    for path in _sa(library).glob("revel_chr1*"):
        path.unlink()

    api.data.get(_params(library))

    manifest = _manifest(library)
    assert manifest["gff3"]["verified"].startswith("Ensembl CHECKSUMS")
    assert manifest["databases"]["revel_chr1"]["records"] == 1
    assert api.ref.status(RefStatusParams(ref=lib)).details["acmgData"]["installed"]


@needs_fastvep
def test_copied_library_is_reused_without_redownload_including_root_receipts(
    publishers, library, tmp_path, _full_library_template
):
    """PR #2564 review: copy_built_acmg_library must rebase download receipts
    everywhere in the copied library (including root GFF3 receipts), so a second
    `data get acmg-data` run against a new server reuses the copied files with no
    re-download."""
    lib, spliceai = library
    tpl_lib, tpl_spliceai, tpl_url = _full_library_template
    staged_tpl = tmp_path / "staged_tpl"
    staged_spliceai = _write_cached_spliceai(tmp_path / "staged_sp")
    copy_built_acmg_library(
        tpl_lib,
        tpl_spliceai,
        staged_tpl,
        staged_spliceai,
        template_url=tpl_url,
        dest_url=tpl_url,
    )
    gff3_file = staged_tpl / "downloads" / "acmg" / GFF3
    gff3_bytes = gff3_file.read_bytes()
    gff3_file.with_name(f"{GFF3}.download.json").write_text(
        json.dumps(
            {
                "verification": "trust-on-first-use",
                "url_sha256": hashlib.sha256(
                    f"{tpl_url}ensembl/{GFF3}".encode()
                ).hexdigest(),
                "sha256": hashlib.sha256(gff3_bytes).hexdigest(),
                "size": len(gff3_bytes),
                "etag": None,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    copy_built_acmg_library(
        staged_tpl,
        staged_spliceai,
        lib,
        spliceai,
        template_url=tpl_url,
        dest_url=publishers.url_for(""),
    )

    # First: a no-op second `data get acmg-data` run reuses the copied library with
    # zero downloads.
    api.data.get(_params(library))
    assert _gets(publishers) == 0

    # Second: force `data get acmg-data` to re-verify both the root GFF3 receipt and
    # a source receipt under `acmg/sources`; both must match the rebased server
    # URLs and be reused with no re-download of either file.
    manifest = _manifest(library)
    del manifest["gff3"]
    del manifest["databases"]["omim"]
    (_sa(library) / "acmg_data.json").write_text(json.dumps(manifest), encoding="utf-8")
    publishers.paths.clear()
    publishers.requests.clear()

    api.data.get(_params(library))

    assert f"ensembl/{GFF3}" not in publishers.get_paths
    assert "clingen.csv" not in publishers.get_paths
    manifest = _manifest(library)
    assert manifest["gff3"]["verified"].startswith("Ensembl CHECKSUMS")
    assert manifest["databases"]["omim"]["records"] == 1
    copied_receipt = json.loads(
        (lib / "downloads" / "acmg" / f"{GFF3}.download.json").read_text(
            encoding="utf-8"
        )
    )
    assert (
        copied_receipt["url_sha256"]
        == hashlib.sha256(publishers.url_for(f"ensembl/{GFF3}").encode()).hexdigest()
    )


def test_a_dry_run_leaves_the_last_builds_result_manifest(publishers, library):
    """#1010 review: a dry run with ref/acmg already there replaced the last
    build's acmg_data.manifest.json with its own empty inventory."""
    acmg = library[0] / "downloads" / "acmg"
    acmg.mkdir(parents=True)
    previous = acmg / "acmg_data.manifest.json"
    previous.write_text('{"outputs": ["the last build"]}\n', encoding="utf-8")

    api.data.get(_params(library, dry_run=True))

    assert previous.read_text(encoding="utf-8") == '{"outputs": ["the last build"]}\n'


def test_site_data_update_preserves_a_non_object_manifest(tmp_path):
    from wgsextract_cli.core.acmg_manifest import record_site_data

    manifest = tmp_path / "acmg_data.json"
    manifest.write_text('["old build"]', encoding="utf-8")
    with pytest.raises(WGSExtractError, match="JSON object"):
        record_site_data(tmp_path, "per-run")
    assert manifest.read_text(encoding="utf-8") == '["old build"]'


@pytest.mark.parametrize("damage", ["{not json", '{"databases": {"x": 1}}'])
def test_ref_status_reports_an_unreadable_acmg_manifest_instead_of_failing(
    library, damage
):
    """#1010 review: an invalid acmg_data.json made all of `ref status` (and
    the app's --values call) fail."""
    sa = _sa(library)
    sa.mkdir(parents=True)
    (sa / "acmg_data.json").write_text(damage, encoding="utf-8")

    status = api.ref.status(RefStatusParams(ref=library[0]))

    acmg = status.details["acmgData"]
    assert not acmg["installed"] and acmg["problem"]
    assert "unusable" in status.text


def test_revel_is_cut_one_chromosome_at_a_time(tmp_path):
    """#1010 review: every chromosome's REVEL CSV was written before any was
    built, about 6.5 GB for the genome, beyond the disk check's estimate; a
    CSV now waits for its slot, so those built and removed are all there is."""
    rows = (FIXTURES / "revel.csv").read_text(encoding="utf-8").splitlines(keepends=True)  # fmt: skip
    header, row = rows[0], rows[1]
    body = "".join(row.replace("1,", f"{c},", 1) for c in ("1", "2", "3"))
    zipped = tmp_path / "revel.zip"
    with zipfile.ZipFile(zipped, "w") as archive:
        archive.writestr("revel_with_transcript_ids", header + body)
    parts = tmp_path / "parts"
    present = []

    for chromosome, part in acmg_data.split_revel(
        zipped,
        ["chr1", "chr3"],
        parts,
        lambda: present.append(len(list(parts.iterdir()))),
    ):
        assert part.read_text(encoding="utf-8").count("\n") == 2, (
            chromosome
        )  # header and row
        part.unlink()

    assert present == [0, 0]  # nothing left waiting when the next is started


def test_spliceai_manifest_rehashes_after_same_size_rewrite(tmp_path: Path) -> None:
    data = (FIXTURES / "spliceai.vcf").read_text(encoding="utf-8")
    data = data.replace("##INFO=", "##reference=GRCh38\n##INFO=", 1)
    path = tmp_path / "spliceai.vcf.gz"
    fast_bgzip_index_text(path, data)
    plan = _acmg_data_plan.Plan(tmp_path, tmp_path, "116", ["chr1"], path)
    _acmg_data_build._Build(plan, None, lambda _: None).prepare_spliceai()
    before = path.stat()

    # BGZF's MTIME field isn't used by the index and is always four bytes.
    with path.open("r+b") as stream:
        stream.seek(4)
        stream.write(b"\x01\x00\x00\x00")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    run = _acmg_data_build._Build(plan, None, lambda _: None)
    run.prepare_spliceai()

    entry = run.manifest["sources"]["spliceai"]["files"][path.name]
    assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


@needs_fastvep
def test_spliceai_provenance_and_sha256_are_those_of_the_file_used(
    publishers, library, tmp_path, _full_library_template
):
    """#1010 review: a --spliceai-file was recorded (and copied into
    acmg_summary.json) as Ensembl's MANE SNVs, and had no SHA-256."""
    lib, spliceai = library
    _seed_library(
        _full_library_template,
        library,
        publishers,
        drop_sources=("spliceai",),
        drop_databases=("spliceai_chr1",),
    )
    api.data.get(_params(library))

    recorded = _manifest(library)["sources"]["spliceai"]
    assert recorded["url"] == "" and "--spliceai-file" in recorded["label"]
    entry = recorded["files"][spliceai.name]
    assert entry["sha256"] == hashlib.sha256(spliceai.read_bytes()).hexdigest()


@needs_fastvep
def test_a_new_clinvar_release_is_fetched_with_the_download_cache_on(
    publishers, library, tmp_path, monkeypatch, _full_library_template
):
    """#1010 review: with [dev] download_cache on, the URL-keyed cache gave
    back last week's ClinVar, which then failed the new release's MD5 on
    every rerun."""
    from wgsextract_cli.core.config import settings

    _seed_library(
        _full_library_template,
        library,
        publishers,
        drop_sources=("clinvar",),
        drop_databases=("clinvar",),
    )
    monkeypatch.setitem(settings, "dev", {"download_cache": True})
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    api.data.get(_params(library))
    newer = gzip.compress((FIXTURES / "clinvar.vcf").read_bytes() + b"\n", mtime=0)
    publishers.files["clinvar.vcf.gz"] = newer
    publishers.files["clinvar.vcf.gz.md5"] = (
        f"{_md5(newer)}  /pub/clinvar_20261115.vcf.gz\n".encode()
    )
    manifest = _manifest(library)
    del manifest["databases"]["clinvar"]
    (_sa(library) / "acmg_data.json").write_text(json.dumps(manifest), encoding="utf-8")

    api.data.get(_params(library))

    assert _manifest(library)["sources"]["clinvar"]["release"] == "20261115"


@needs_fastvep
def test_a_phylop_download_whose_build_failed_is_kept_for_the_rerun(
    publishers, library, _full_library_template
):
    """#1010 review: the cleanup after a failed source deleted the phyloP
    download (and any resumable .partial) the recovery message says a rerun
    resumes, so the rerun downloaded it all again."""
    _seed_library(
        _full_library_template,
        library,
        publishers,
        drop_sources=("phylop",),
        drop_databases=("phylop_chr1",),
    )
    broken = gzip.compress(b"not a wigFix file\n", mtime=0)
    publishers.files["phylop/chr1.phyloP100way.wigFix.gz"] = broken
    publishers.files["phylop/md5sum.txt"] = (
        f"{_md5(broken)}  chr1.phyloP100way.wigFix.gz\n".encode()
    )

    with pytest.raises(api.CommandFailed, match="phylop_chr1"):
        api.data.get(_params(library))
    publishers.paths.clear()
    with pytest.raises(api.CommandFailed, match="phylop_chr1"):
        api.data.get(_params(library))

    # Only the plan's HEAD for its size: no second download.
    assert publishers.paths.count("phylop/chr1.phyloP100way.wigFix.gz") == 1


@needs_fastvep
def test_the_library_drive_is_checked_when_the_databases_go_elsewhere(
    publishers, library, tmp_path, monkeypatch
):
    """#1010 review: only --sa-dir's drive was checked, so a roomy external
    --sa-dir let the downloads fill a nearly full library drive."""
    lib, _ = library
    real = shutil.disk_usage

    def usage(path):
        free = 1 if Path(path).is_relative_to(lib) else 10**15
        return SimpleNamespace(total=real(path).total, used=0, free=free)

    monkeypatch.setattr(shutil, "disk_usage", usage)

    with pytest.raises(
        api.CommandFailed, match=rf"needs about .* free for {re.escape(str(lib))}"
    ):
        api.data.get(_params(library, sa_dir=tmp_path / "external"))
    assert _gets(publishers) == 0


@needs_fastvep
def test_ctrl_c_stops_the_queued_builds_and_the_preparation(
    publishers: RangeServer,
    library: tuple[Path, Path],
    _full_library_template: tuple[Path, Path | None, str],
) -> None:
    """#1760: interrupt only once the build and preparation are both in flight."""
    _seed_library(
        _full_library_template,
        library,
        publishers,
        drop_sources=("gnomad", "revel", "phylop", "spliceai"),
        drop_databases=("gnomad_chr1", "revel_chr1", "phylop_chr1", "spliceai_chr1"),
    )
    started = {path: threading.Event() for path in ("gnomad/chr1.vcf.bgz", "revel.zip")}
    disconnected = {path: threading.Event() for path in started}
    release = threading.Event()
    finished = threading.Event()
    publishers.body_pause_timeout = None
    for path, event in started.items():
        publishers.body_pauses[path] = (1, event, release)
        publishers.body_disconnects[path] = disconnected[path]

    def interrupt_once_streaming() -> None:
        # #1844: allow slow setup, but interrupt to unwind if a stream never starts.
        deadline = time.monotonic() + 60
        for event in started.values():
            if not event.wait(max(0, deadline - time.monotonic())):
                break
        if not finished.is_set():
            _thread.interrupt_main()

    watcher = threading.Thread(target=interrupt_once_streaming)
    watcher.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            api.data.get(_params(library, threads=1))
        for path, event in started.items():
            assert event.is_set(), f"{path} did not start before Ctrl-C"
        for path, event in disconnected.items():
            assert event.wait(2), f"Ctrl-C left {path} open"
    finally:
        finished.set()
        for event in started.values():
            event.set()
        release.set()
        watcher.join()

    manifest = _manifest(library)
    assert not any(name.endswith("_chr1") for name in manifest["databases"])
    assert "phylop/md5sum.txt" not in publishers.get_paths


def _link(link: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("can't create symlinks here")


def test_a_server_checks_the_library_and_folders_ref_acmg_data_writes(
    tmp_path, monkeypatch
):
    """#1010 review: with ref omitted the configured library wasn't checked
    against serve --allow, and a ref/acmg or sa folder linked out of an
    allowed library led the downloads and databases outside it."""
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.server.operation_specs import find_spec as find
    from wgsextract_cli.server.path_guard import (
        PathGuard,
        RequestError,
        params_from_json,
    )

    op = find("data/get")
    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    allowed.mkdir()
    monkeypatch.setitem(settings, "reference_library", str(outside / "lib"))
    with pytest.raises(RequestError, match="outside the folders"):
        PathGuard([allowed]).check(params_from_json(op, {"dataset": "acmg-data"}))

    lib = allowed / "lib"
    PathGuard([allowed]).check(
        params_from_json(op, {"dataset": "acmg-data", "ref": str(lib)})
    )
    _link(lib / "downloads" / "acmg", outside / "acmg")
    with pytest.raises(RequestError, match="outside the folders"):
        PathGuard([allowed]).check(
            params_from_json(op, {"dataset": "acmg-data", "ref": str(lib)})
        )

    other = allowed / "other"
    _link(other / "downloads" / "acmg" / "sa", outside / "sa")
    with pytest.raises(RequestError, match="outside the folders"):
        PathGuard([allowed]).check(
            params_from_json(op, {"dataset": "acmg-data", "ref": str(other)})
        )


def test_a_server_checks_the_gff3_vcf_acmg_finds_through_its_databases(tmp_path):
    """#1010 review: an allowed databases folder whose acmg_data.json names a
    GFF3 elsewhere made health acmg read it, and write fastVEP's transcript cache
    beside it, outside serve --allow and without the job lock on that folder."""
    from wgsextract_cli.server.operation_specs import find_spec as find
    from wgsextract_cli.server.path_guard import (
        PathGuard,
        RequestError,
        params_from_json,
    )

    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    sa = allowed / "lib" / "downloads" / "acmg" / "sa"
    sa.mkdir(parents=True)
    outside.mkdir()
    gff3 = outside / GFF3
    gff3.write_bytes(b"")
    (sa / "acmg_data.json").write_text(
        json.dumps({"gff3": {"file": str(gff3)}}), encoding="utf-8"
    )
    vcf = allowed / "in.vcf.gz"
    request = {"input": str(vcf), "research_acmg": True}
    op = find("health/acmg")

    for given in ({"sa_dir": str(sa)}, {"ref": str(allowed / "lib")}):
        params = params_from_json(op, {**request, **given})
        with pytest.raises(RequestError, match="outside the folders"):
            PathGuard([allowed]).check(params)
        assert outside in set(params.write_folders())
    PathGuard([tmp_path]).check(params_from_json(op, {**request, "sa_dir": str(sa)}))


@pytest.mark.parametrize(
    "linked",
    [
        "downloads/acmg/sa/sites",
        "downloads/spliceai_hg38.vcf.gz",
        "downloads/spliceai_hg38.vcf.gz.tbi",
    ],
)
def test_a_server_checks_the_per_run_cache_and_spliceai_vcf_vcf_acmg_uses(
    tmp_path, linked
):
    """Issue 629: per-run site data writes the databases folder's sites/ cache
    and reads the library's SpliceAI VCF; either linked out of an allowed
    library would lead the run outside serve --allow."""
    from wgsextract_cli.server.operation_specs import find_spec as find
    from wgsextract_cli.server.path_guard import (
        PathGuard,
        RequestError,
        params_from_json,
    )

    allowed, outside = tmp_path / "allowed", tmp_path / "outside"
    lib = allowed / "lib"
    (lib / "downloads" / "acmg" / "sa").mkdir(parents=True)
    _link(lib / linked, outside / "target")
    op = find("health/acmg")
    request = {
        "input": str(allowed / "in.vcf.gz"),
        "research_acmg": True,
        "site_data": "per-run",
    }

    params = params_from_json(op, {**request, "ref": str(lib)})
    with pytest.raises(RequestError, match="outside the folders"):
        PathGuard([allowed]).check(params)
    library = {**request, "ref": str(lib), "site_data": "library"}
    PathGuard([allowed]).check(params_from_json(op, library))
    # The job lock covers the cache a per-run job writes.
    assert lib / "downloads" / "acmg" / "sa" / "sites" in set(params.write_folders())


def _input(tmp_path: Path, extra: str = "") -> Path:
    if not extra:
        vcf_bytes, tbi_bytes = _base_input_vcf()
        vcf = tmp_path / "in_vep.vcf.gz"
        vcf.write_bytes(vcf_bytes)
        Path(f"{vcf}.tbi").write_bytes(tbi_bytes)
        return vcf
    lines = (FIXTURES / "in_vep.vcf").read_text(encoding='utf-8').splitlines(keepends=True)  # fmt: skip
    at = next(i for i, line in enumerate(lines) if line.startswith("1\t2500\t"))
    return _bgzf_indexed(
        tmp_path / "in_vep.vcf.gz", "".join([*lines[:at], extra, *lines[at:]])
    )


def _acmg_run(lib: Path, vcf: Path, out: Path, site_data: str = "library"):
    return api.health.acmg(
        HealthAcmgParams(
            research_acmg=True,
            input=vcf,
            ref=lib / "genomes" / "genome.fa",
            outdir=out,
            site_data=site_data,
        ),
        check=False,
    )


@needs_fastvep
def test_per_run_gnomad_and_spliceai_classify_as_the_full_databases_do(
    publishers, library, tmp_path, _full_library_template
):
    # Issue 629: a whole genome's gnomAD and SpliceAI databases are tens of GB;
    # read per run, only the input's sites are fetched and built.
    lib, _ = library
    _seed_library(
        _full_library_template,
        library,
        publishers,
        drop_sources=("gnomad", "spliceai"),
        drop_databases=("gnomad_chr1", "spliceai_chr1"),
    )
    api.data.get(_params(library, site_data="per-run"))
    manifest = _manifest(library)
    assert manifest["site_data"] == "per-run"
    built = {e["source"] for e in manifest["databases"].values()}
    assert not built & {"gnomad", "spliceai"}
    assert "gnomad/chr1.vcf.bgz" not in publishers.paths
    status = api.ref.status(RefStatusParams(ref=lib)).details["acmgData"]
    assert status["installed"] and status["siteData"] == "per-run"

    vcf = _input(tmp_path, SHIFTED_DELETION)
    first = _acmg_run(lib, vcf, tmp_path / "per_run", site_data="per-run")
    assert first.exit_code == 0, first.error
    per_run = _acmg(tmp_path / "per_run" / "acmg_annotated.vcf.gz")
    # gnomAD holds the deletion left-aligned, 5 bases before where it's written.
    assert per_run[1673]["ACMG_CLASS"] == "B"
    assert per_run[1150]["ACMG_CLASS"] == "B"
    summary = json.loads(
        (tmp_path / "per_run" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    read = summary["site_data"]["per_run"]
    assert read["gnomad"]["chr1"]["records"] == 2
    assert read["gnomad"]["chr1"]["bytes_read"] > 0
    assert read["spliceai"]["chr1"]["cached"] is False
    assert "acmg_data_terms" in {w.code for w in first.warnings}

    # The same sites again: the databases are reused, nothing is read.
    gets = len(publishers.gets())
    again = _acmg_run(lib, vcf, tmp_path / "again", site_data="per-run")
    assert len(publishers.gets()) == gets
    assert _acmg(tmp_path / "again" / "acmg_annotated.vcf.gz") == per_run
    summary = json.loads(
        (tmp_path / "again" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["site_data"]["per_run"]["gnomad"]["chr1"]["cached"] is True
    assert again.exit_code == 0

    # Built whole, they give every record the same class and criteria.
    api.data.get(_params(library, site_data="library"))
    full = _acmg_run(lib, vcf, tmp_path / "library")
    assert full.exit_code == 0, full.error
    assert _acmg(tmp_path / "library" / "acmg_annotated.vcf.gz") == per_run
    summary = json.loads(
        (tmp_path / "library" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["site_data"]["per_run"] == {}

    # Per run beside them: theirs are left out, and left as they were (a
    # per-run SpliceAI database was once copied over the library's).
    forced = _acmg_run(lib, vcf, tmp_path / "forced", site_data="per-run")
    assert forced.exit_code == 0, forced.error
    assert _acmg(tmp_path / "forced" / "acmg_annotated.vcf.gz") == per_run
    for entry in _manifest(library)["databases"].values():
        if entry.get("sha256"):
            data = (_sa(library) / entry["file"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == entry["sha256"], entry["file"]


@needs_fastvep
@pytest.mark.parametrize(
    ("missing", "named"),
    [("gnomad/chr1.vcf.bgz", "lack gnomAD"),
     ("spliceai.vcf.gz", "SpliceAI")],
)  # fmt: skip
def test_per_run_refuses_when_the_publisher_has_no_data(
    publishers, library, tmp_path, missing, named, _per_run_no_spliceai_template
):
    # A source that can't be read per run is refused, as a library without it
    # is: fastVEP alone would classify without it, which reads as VUS.
    lib, _ = library
    tpl_lib, _, tpl_url = _per_run_no_spliceai_template
    copy_built_acmg_library(
        tpl_lib,
        None,
        lib,
        None,
        template_url=tpl_url,
        dest_url=publishers.url_for(""),
    )
    publishers.statuses[missing] = 404
    publishers.paths.clear()
    result = _acmg_run(lib, _input(tmp_path), tmp_path / "out", site_data="per-run")
    assert result.exit_code == 1
    assert result.error is not None and named in result.error.message
    assert missing in publishers.paths
    assert not (tmp_path / "out" / "acmg_annotated.vcf.gz").exists()


def test_per_run_refuses_to_copy_library_databases_it_cannot_link(
    tmp_path, monkeypatch
):
    """Issue 629: where links can't be made (Windows without symlink rights,
    the output on another drive), the run folder copied every library
    database, gnomAD's included, onto the output drive."""
    import os

    from wgsextract_cli.core import acmg_sites
    from wgsextract_cli.core.utils import WGSExtractError

    library, cache = tmp_path / "sa", tmp_path / "sites" / "entry"
    library.mkdir()
    cache.mkdir(parents=True)
    (library / "clinvar.osa2").write_bytes(b"library")
    (cache / "gnomad_chr1.osa2").write_bytes(b"per run")
    per_run = acmg_sites.SiteDatabase("gnomad", "chr1", cache, ["gnomad_chr1.osa2"])

    def refuse(*_args, **_kwargs):
        raise OSError("links not allowed")

    monkeypatch.setattr(os, "link", refuse)
    monkeypatch.setattr(os, "symlink", refuse)
    with pytest.raises(WGSExtractError, match="library's drive"):
        acmg_sites.link_folder(library, set(), [per_run], tmp_path / "run")
    assert not (tmp_path / "run" / "clinvar.osa2").exists()

    (library / "clinvar.osa2").unlink()
    acmg_sites.link_folder(library, set(), [per_run], tmp_path / "run2")
    assert (tmp_path / "run2" / "gnomad_chr1.osa2").read_bytes() == b"per run"
