"""Integrity of annotation-score downloads (#1245), against a loopback server."""

import gzip
import hashlib
import json
import os
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import annotation_resources, pharmgkb
from wgsextract_cli.core.annotation_resources import REVEL_URLS
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.ref_library import downloads, processing, removal, segmented
from wgsextract_cli.core.ref_library.download_manifest import manifest_path

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

DOWNLOAD_WATCHDOG = 60
_SITES_CACHE_DIR: Path | None = None


@pytest.fixture(scope="module", autouse=True)
def _bind_sites_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _SITES_CACHE_DIR
    _SITES_CACHE_DIR = shared_basetemp_cache(
        tmp_path_factory, "annotation-downloads-sites"
    )


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)


@pytest.fixture
def server(monkeypatch):
    """Serves server.files; any other path is a 404."""
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    with serving(None) as srv:
        yield srv


@pytest.mark.parametrize("use_segments", [False, True])
def test_1901_failed_publication_does_not_leave_a_first_use_manifest(
    server, tmp_path, monkeypatch, use_segments
):
    server.files["resource"] = b"data"
    server.etags = True
    if use_segments:
        monkeypatch.setattr(segmented, "SEGMENTED_MIN_SIZE", 1)
    dest = tmp_path / "resource.gz"
    dest.mkdir()
    existing = dest / "keep"
    existing.write_bytes(b"keep")

    assert not downloads.download_file(server.url_for("resource"), str(dest))

    assert existing.read_bytes() == b"keep"
    assert not manifest_path(dest).exists()
    assert Path(f"{dest}.partial").read_bytes() == b"data"


def test_1901_failed_archive_manifest_write_restores_previous_destination(
    server, tmp_path, monkeypatch
):
    dest = tmp_path / "resource.gz"
    dest.write_bytes(b"old")
    key = tmp_path / "records" / dest.name
    server.files["resource"] = b"new"
    replace = os.replace

    def deny_manifest_rename(source, target):
        if Path(target) == manifest_path(key):
            raise PermissionError("could not write manifest")
        return replace(source, target)

    monkeypatch.setattr(os, "replace", deny_manifest_rename)
    assert not downloads.download_file(
        server.url_for("resource"), str(dest), manifest_for=key
    )
    assert dest.read_bytes() == b"old"
    assert Path(f"{dest}.partial").read_bytes() == b"new"
    assert not manifest_path(key).exists()


def test_1901_concurrent_download_cannot_rebind_an_active_partial(
    server, tmp_path, monkeypatch
):
    dest = tmp_path / "resource.gz"
    server.files.update({"first": b"data", "other": b"changed"})
    writing, release, second_started, second_waiting = (
        threading.Event() for _ in range(4)
    )
    second_tid: list[int] = []
    real_lock = downloads.publication_lock

    def _tracking_lock(path, *args, **kwargs):
        if second_tid and threading.get_ident() == second_tid[0]:
            second_waiting.set()
        return real_lock(path, *args, **kwargs)

    monkeypatch.setattr(downloads, "publication_lock", _tracking_lock)

    def pause(*_progress):
        writing.set()
        assert release.wait(timeout=DOWNLOAD_WATCHDOG)

    def another_source():
        second_tid.append(threading.get_ident())
        second_started.set()
        return downloads.download_file(server.url_for("other"), str(dest))

    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(
            downloads.download_file, server.url_for("first"), str(dest), pause
        )
        try:
            assert writing.wait(timeout=DOWNLOAD_WATCHDOG)
            second = threads.submit(another_source)
            assert second_started.wait(timeout=DOWNLOAD_WATCHDOG)
            assert second_waiting.wait(timeout=DOWNLOAD_WATCHDOG)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.05)
        finally:
            release.set()
        assert first.result(timeout=DOWNLOAD_WATCHDOG)
        assert not second.result(timeout=DOWNLOAD_WATCHDOG)
    assert dest.read_bytes() == b"data"
    assert "other" not in server.get_paths


def _serve_cadd(server, name: str, data: bytes, index: bytes) -> None:
    for suffix, body in (("", data), (".tbi", index)):
        path = f"GRCh37/{name}{suffix}"
        server.files[path] = body
        md5 = hashlib.md5(body, usedforsecurity=False).hexdigest()
        server.files[f"{path}.md5"] = f"{md5}  {name}{suffix}\n".encode()


def _cadd_with_table_only(tmp_path, monkeypatch, server, table_data: bytes) -> Path:
    """Indels installed; the SNV table in place but not its index."""
    monkeypatch.setattr(annotation_resources, "CADD_BASE_URL", server.base)
    _serve_cadd(server, "gnomad.genomes-exomes.r4.0.indel.tsv.gz", b"i", b"ii")
    _serve_cadd(server, "whole_genome_SNVs.tsv.gz", b"snv table", b"snv index")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    for name in ("cadd_indel_hg19.tsv.gz", "cadd_indel_hg19.tsv.gz.tbi"):
        (downloads / name).write_bytes(b"installed")
    table = downloads / "cadd_hg19.tsv.gz"
    table.write_bytes(table_data)
    return table


def test_1245_cadd_fetches_only_the_missing_index_of_a_complete_table(
    tmp_path, monkeypatch, server
):
    """#1245: a complete SNV table whose .tbi fetch failed was fetched again
    (85 GB) on the next run; now it is checked and only the index fetched."""
    table = _cadd_with_table_only(tmp_path, monkeypatch, server, b"snv table")

    api.data.get(api.DataGetParams(dataset="cadd", ref=tmp_path, build="hg19"))

    assert "GRCh37/whole_genome_SNVs.tsv.gz" not in server.get_paths
    assert "GRCh37/whole_genome_SNVs.tsv.gz.tbi" in server.get_paths
    assert table.read_bytes() == b"snv table"
    assert Path(f"{table}.tbi").read_bytes() == b"snv index"


def test_1245_cadd_keeps_a_table_that_fails_its_md5_and_fetches_nothing(
    tmp_path, monkeypatch, server
):
    """A table this run didn't download may be the user's own: it is reported,
    never replaced or removed."""
    table = _cadd_with_table_only(tmp_path, monkeypatch, server, b"another table")

    with pytest.raises(api.CommandFailed, match="CADD"):
        api.data.get(api.DataGetParams(dataset="cadd", ref=tmp_path, build="hg19"))

    assert not any(
        p.startswith("GRCh37/whole_genome_SNVs.tsv.gz") and not p.endswith(".md5")
        for p in server.get_paths
    )
    assert table.read_bytes() == b"another table"
    assert not Path(f"{table}.tbi").exists()


@pytest.mark.parametrize("corrupt", [False, True])
def test_1901_cadd_checks_publisher_md5_before_installing(
    tmp_path, monkeypatch, server, corrupt
):
    monkeypatch.setattr(annotation_resources, "CADD_BASE_URL", server.base)
    indel, snv = "gnomad.genomes-exomes.r4.0.indel.tsv.gz", "whole_genome_SNVs.tsv.gz"
    _serve_cadd(server, indel, b"indel", b"indel index")
    _serve_cadd(server, snv, b"snv", b"snv index")
    if corrupt:
        server.files[f"GRCh37/{indel}"] = b"corrupt"
    params = api.DataGetParams(dataset="cadd", ref=tmp_path, build="hg19")
    install = tmp_path / "downloads"

    if corrupt:
        with pytest.raises(api.CommandFailed):
            api.data.get(params)
        assert not [path for path in install.iterdir() if not path.name.startswith(".")]
    else:
        api.data.get(params)
        assert (install / "cadd_indel_hg19.tsv.gz").read_bytes() == b"indel"
        assert (install / "cadd_hg19.tsv.gz.tbi").read_bytes() == b"snv index"
        assert not list(install.glob("*.download.json"))
        requested = list(server.get_paths)
        api.data.get(params)
        assert server.get_paths == requested


def test_1245_revel_that_differs_from_its_pinned_digest_is_not_installed(
    tmp_path, monkeypatch, server
):
    """#1245: REVEL was installed from plain http with nothing to check it
    against; bytes that differ from the pinned SHA-256 are now refused."""
    for build in REVEL_URLS:
        server.files[f"{build}/revel"] = gzip.compress(b"#Chr\tStart\n1\t100\n")
        url = server.url_for(f"{build}/revel")
        monkeypatch.setitem(REVEL_URLS, build, url)
        monkeypatch.setitem(annotation_resources.REVEL_SHA256, url, "0" * 64)

    with pytest.raises(api.CommandFailed):
        api.data.get(api.DataGetParams(dataset="revel", ref=tmp_path))

    for build in REVEL_URLS:
        assert not (tmp_path / "downloads" / f"revel_{build}.tsv.gz").exists()


def _indexed_sites(tmp_path, name, alt="G"):
    if _SITES_CACHE_DIR is not None:
        cache_dir = _SITES_CACHE_DIR
        entry = cache_dir / f"sites-{alt}"
        marker = entry / "complete"
        cached_gz = entry / "sites.vcf.gz"
        cached_tbi = entry / "sites.vcf.gz.tbi"
        if not (marker.is_file() and cached_gz.is_file() and cached_tbi.is_file()):
            cache_dir.mkdir(parents=True, exist_ok=True)
            with build_lock(str(entry) + ".lock"):
                if not (
                    marker.is_file() and cached_gz.is_file() and cached_tbi.is_file()
                ):
                    staging = cache_dir / f"sites-{alt}-staging.{os.getpid()}"
                    shutil.rmtree(staging, ignore_errors=True)
                    staging.mkdir(parents=True)
                    try:
                        plain = staging / "sites.vcf"
                        plain.write_text(
                            "##fileformat=VCFv4.2\n"
                            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
                            f"1\t10\t.\tA\t{alt}\t.\tPASS\t.\n",
                            encoding="utf-8",
                            newline="\n",
                        )
                        bgzip_index(plain)
                        (staging / "complete").touch()
                        if entry.exists():
                            shutil.rmtree(entry)
                        staging.rename(entry)
                    finally:
                        shutil.rmtree(staging, ignore_errors=True)
        dest_gz = tmp_path / f"{name}.vcf.gz"
        shutil.copy2(cached_gz, dest_gz)
        shutil.copy2(cached_tbi, tmp_path / f"{name}.vcf.gz.tbi")
        return dest_gz
    plain = tmp_path / f"{name}.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        f"1\t10\t.\tA\t{alt}\t.\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    return Path(bgzip_index(plain))


@needs_htslib
@pytest.mark.parametrize("failure", ["error-page", "truncated-bgzf"])
def test_1901_spliceai_retry_does_not_pin_a_malformed_download(
    tmp_path, monkeypatch, server, failure
):
    dest = tmp_path / "downloads" / "spliceai_hg38.vcf.gz"
    monkeypatch.setitem(
        annotation_resources.SPLICEAI_URLS, "hg38", server.url_for("spliceai.vcf.gz")
    )
    source = _indexed_sites(tmp_path, "upstream")
    data = source.read_bytes()
    server.files["spliceai.vcf.gz"] = (
        b"<html>maintenance</html>" if failure == "error-page" else data[:-1]
    )
    params = api.DataGetParams(dataset="spliceai", ref=tmp_path)
    with pytest.raises(api.CommandFailed):
        api.data.get(params)
    assert not dest.exists()
    assert not manifest_path(dest).exists()

    server.files["spliceai.vcf.gz"] = data
    server.files["spliceai.vcf.gz.tbi"] = Path(f"{source}.tbi").read_bytes()
    api.data.get(params)
    assert dest.read_bytes() == source.read_bytes()
    assert Path(f"{dest}.tbi").is_file()


def test_1901_pharmgkb_delete_cannot_remove_an_active_download(
    tmp_path, monkeypatch, server
):
    server.files["clinical.zip"] = b"data"
    monkeypatch.setattr(pharmgkb, "CLINICAL_URL", server.url_for("clinical.zip"))
    monkeypatch.setattr(pharmgkb, "VARIANTS_URL", server.url_for("missing.zip"))
    real_removal_lock = removal.exclusive_lock

    def _fast_removal_lock(path, timeout=30, **kwargs):
        return real_removal_lock(path, timeout=min(timeout, 0.03), **kwargs)

    monkeypatch.setattr(removal, "exclusive_lock", _fast_removal_lock)
    started, release, cancel = (threading.Event() for _ in range(3))
    server.body_pauses["clinical.zip"] = (None, started, release)
    with ThreadPoolExecutor(max_workers=1) as threads:
        install = threads.submit(pharmgkb.download_pharmgkb, str(tmp_path), cancel)
        try:
            assert started.wait(timeout=DOWNLOAD_WATCHDOG)
            with pytest.raises(api.CommandFailed, match="waiting for lock"):
                api.data.remove(api.DataRemoveParams(dataset="pharmgkb", ref=tmp_path))
        finally:
            cancel.set()
            release.set()
        assert not install.result(timeout=DOWNLOAD_WATCHDOG)


@needs_htslib
def test_1901_spliceai_does_not_index_changed_managed_bytes(
    tmp_path, monkeypatch, server
):
    source = _indexed_sites(tmp_path, "upstream")
    server.files["spliceai.vcf.gz"] = source.read_bytes()
    server.files["spliceai.vcf.gz.tbi"] = Path(f"{source}.tbi").read_bytes()
    monkeypatch.setitem(
        annotation_resources.SPLICEAI_URLS, "hg38", server.url_for("spliceai.vcf.gz")
    )
    library = tmp_path / "reflib"
    params = api.DataGetParams(dataset="spliceai", ref=library)
    api.data.get(params)
    requested = list(server.get_paths)
    dest = library / "downloads" / "spliceai_hg38.vcf.gz"
    index = Path(f"{dest}.tbi")
    index.unlink()
    changed = _indexed_sites(tmp_path, "changed", alt="T").read_bytes()
    dest.write_bytes(changed)

    with network_options("off", allow_large=False), pytest.raises(api.CommandFailed):
        api.data.get(params)
    assert dest.read_bytes() == changed
    assert not index.exists()
    assert server.get_paths == requested

    dest.write_bytes(source.read_bytes())
    with network_options("off", allow_large=False):
        api.data.get(params)
    assert index.is_file()
    assert server.get_paths == requested


@needs_htslib
@pytest.mark.parametrize("state", ["single", "segmented", "other-url"])
def test_1901_gnomad_keeps_url_bound_resume_state(tmp_path, monkeypatch, server, state):
    data = _indexed_sites(tmp_path, "sites").read_bytes()
    server.files["sites.vcf.bgz"] = data
    server.etags = True
    url = server.url_for("sites.vcf.bgz")
    monkeypatch.setattr(processing, "GNOMAD_URLS", {"hg19": url})
    folder = tmp_path / "ref"
    folder.mkdir()
    dest = folder / "gnomad_hg19.vcf.bgz"
    partial = Path(f"{dest}.partial")
    offset = len(data) // 2
    partial.write_bytes(
        data[:offset] + bytes(len(data) - offset)
        if state == "segmented"
        else data[:offset]
    )
    record = {
        "url_sha256": hashlib.sha256(
            (server.url_for("other") if state == "other-url" else url).encode()
        ).hexdigest(),
        "etag": f'"{hashlib.md5(data, usedforsecurity=False).hexdigest()}"',
        "size": len(data),
    }
    if state == "segmented":
        record["received"] = {"0": offset}
    sidecar = Path(f"{partial}.{'segments' if state == 'segmented' else 'source'}")
    sidecar.write_text(json.dumps(record), encoding="utf-8")

    with network_options("full", allow_large=True):
        assert processing.download_gnomad(str(tmp_path))

    assert dest.read_bytes() == data
    assert Path(f"{dest}.tbi").is_file()
    assert not partial.exists()
    assert not sidecar.exists()
    expected_range = (
        None
        if state == "other-url"
        else f"bytes={offset}-{len(data) - 1}"
        if state == "segmented"
        else f"bytes={offset}-"
    )
    assert [r for verb, r in server.requests if verb == "GET"] == [expected_range]


@needs_htslib
def test_1901_cancelled_gnomad_replacement_keeps_old_install_and_no_new_digest(
    tmp_path, monkeypatch, server
):
    source = _indexed_sites(tmp_path, "old")
    old_vcf, old_index = source.read_bytes(), Path(f"{source}.tbi").read_bytes()
    library = tmp_path / "reflib"
    dest = library / "downloads" / "gnomad_hg19.vcf.bgz"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(old_vcf)
    index = Path(f"{dest}.tbi")
    index.write_bytes(old_index)
    server.files["sites.vcf.bgz"] = _indexed_sites(
        tmp_path, "new", alt="T"
    ).read_bytes()
    monkeypatch.setitem(
        annotation_resources.GNOMAD_URLS, "hg19", server.url_for("sites.vcf.bgz")
    )
    monkeypatch.delitem(annotation_resources.GNOMAD_URLS, "hg38")
    cancel = threading.Event()
    download = processing.download_file

    def cancel_after_transfer(*args, **kwargs):
        complete = download(*args, **kwargs)
        if complete:
            cancel.set()
        return complete

    monkeypatch.setattr(processing, "download_file", cancel_after_transfer)
    with network_options("full", allow_large=True):
        assert not processing.download_gnomad(str(library), cancel_event=cancel)

    assert server.get_paths == ["sites.vcf.bgz"]
    assert dest.read_bytes() == old_vcf
    assert index.read_bytes() == old_index
    assert not manifest_path(dest).exists()
    with network_options("off", allow_large=False):
        api.data.check(
            api.DataCheckParams(dataset="gnomad", release="2.1.1", ref=library)
        )


@needs_htslib
def test_1901_recompressed_clinvar_manifest_matches_the_installed_vcf(
    tmp_path, monkeypatch, server
):
    source = _indexed_sites(tmp_path, "upstream")
    raw = gzip.compress(gzip.decompress(source.read_bytes()))
    for build in annotation_resources.CLINVAR_URLS:
        name = f"{build}.vcf.gz"
        server.files[name] = raw
        monkeypatch.setitem(
            annotation_resources.CLINVAR_URLS, build, server.url_for(name)
        )

    api.data.get(api.DataGetParams(dataset="clinvar", ref=tmp_path))

    dest = tmp_path / "downloads/clinvar_hg38.vcf.gz"
    assert dest.read_bytes() != raw
    expected = json.loads(manifest_path(dest).read_text(encoding="utf-8"))["sha256"]
    assert expected == hashlib.sha256(dest.read_bytes()).hexdigest()

    api.data.get(api.DataGetParams(dataset="clinvar", ref=tmp_path))
    assert gzip.decompress(dest.read_bytes()) == gzip.decompress(raw)


@needs_htslib
def test_1901_cancelled_genome_download_does_not_pin_unchecked_source(
    tmp_path, monkeypatch, server
):
    cancel = threading.Event()
    genome = {
        "final": "tiny.fa.gz",
        "label": "tiny",
        "source": "fixture",
        "url": server.url_for("tiny.fa.gz"),
    }
    server.files["tiny.fa.gz"] = b"unvalidated source"
    download = processing.download_file

    def cancel_after_transfer(*args, **kwargs):
        complete = download(*args, **kwargs)
        if complete:
            cancel.set()
        return complete

    with monkeypatch.context() as patch:
        patch.setattr(processing, "download_file", cancel_after_transfer)
        assert not processing.download_and_process_genome(
            genome, str(tmp_path), cancel_event=cancel
        )
    assert not list((tmp_path / "manifests").rglob("*.download.json"))

    server.files["tiny.fa.gz"] = gzip.compress(b">chr1\nACGTACGT\n")
    assert processing.download_and_process_genome(genome, str(tmp_path))
    assert (tmp_path / "genomes" / "tiny.fa.gz.fai").is_file()


@needs_htslib
def test_1901_gnomad_download_is_checked_on_offline_reuse(
    tmp_path, monkeypatch, server
):
    data = _indexed_sites(tmp_path, "sites").read_bytes()
    for build in annotation_resources.GNOMAD_URLS:
        server.files[f"{build}.vcf.bgz"] = data
        monkeypatch.setitem(
            annotation_resources.GNOMAD_URLS, build, server.url_for(f"{build}.vcf.bgz")
        )
    library = tmp_path / "reflib"
    dest = library / "downloads" / "gnomad_hg19.vcf.bgz"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(data)
    index = Path(f"{dest}.tbi")
    index.write_bytes((tmp_path / "sites.vcf.gz.tbi").read_bytes())
    server.files["hg19.vcf.bgz"] = b"not a VCF"
    with pytest.raises(api.CommandFailed):
        api.data.get(api.DataGetParams(dataset="gnomad", ref=library))
    assert dest.read_bytes() == data
    assert index.read_bytes() == (tmp_path / "sites.vcf.gz.tbi").read_bytes()
    server.files["hg19.vcf.bgz"] = data
    downloaded = api.data.get(api.DataGetParams(dataset="gnomad", ref=library))
    assert any(w.code == "download_trust_on_first_use" for w in downloaded.warnings)

    server.files["hg19.vcf.bgz"] = _indexed_sites(
        tmp_path, "changed", alt="T"
    ).read_bytes()
    with pytest.raises(api.CommandFailed):
        api.data.get(api.DataGetParams(dataset="gnomad", ref=library))
    assert dest.read_bytes() == data
    requested = list(server.get_paths)
    with network_options("off", allow_large=False):
        api.data.check(
            api.DataCheckParams(dataset="gnomad", release="2.1.1", ref=library)
        )
        dest.write_bytes(b"x" * len(data))
        with pytest.raises(api.CommandFailed, match="SHA-256"):
            api.data.check(
                api.DataCheckParams(dataset="gnomad", release="2.1.1", ref=library)
            )
    assert server.get_paths == requested


def test_1901_bigwig_download_rejects_another_valid_bigwig_on_reuse(
    tmp_path, monkeypatch, server, caplog
):
    pybigwig = pytest.importorskip("pyBigWig")
    from wgsextract_cli.core.bigwig_resources import PHYLOP_URLS

    def make_bigwig(path, score):
        track = pybigwig.open(str(path), "w")
        track.addHeader([("chr1", 100)])
        track.addEntries("chr1", 0, values=[score], span=1, step=1)
        track.close()

    source = tmp_path / "source.bw"
    make_bigwig(source, 1.0)
    server.files["scores.bw"] = source.read_bytes()
    monkeypatch.setitem(PHYLOP_URLS, "hg19", server.url_for("scores.bw"))
    library = tmp_path / "reflib"
    params = api.DataGetParams(dataset="phylop", ref=library, build="hg19")
    api.data.get(params)
    requested = list(server.get_paths)
    dest = library / "downloads" / "phylop_hg19.bw"
    make_bigwig(dest, 2.0)
    with network_options("off", allow_large=False), pytest.raises(api.CommandFailed):
        api.data.get(params)
    assert server.get_paths == requested
    assert "aside and rerun" in caplog.text
    assert str(dest) in caplog.text


def test_3157_index_check_drains_verbose_tabix_diagnostics(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    processes = []
    timers = []

    def launch(argv, **kwargs):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('diagnostic\\n' * 65536); "
                "sys.stderr.flush(); print('chr1\\t1\\t.\\tA\\tC')",
            ],
            **kwargs,
        )
        processes.append(proc)
        timer = threading.Timer(5, proc.kill)
        timer.start()
        timers.append(timer)
        return proc

    monkeypatch.setattr(annotation_resources, "popen", launch)
    source = tmp_path / "input.vcf.gz"
    source.write_bytes(annotation_resources._BGZF_EOF)
    monkeypatch.setattr(
        annotation_resources,
        "run_command",
        lambda *a, **k: SimpleNamespace(stdout="chr1\n"),
    )
    try:
        annotation_resources._check_indexed(str(source))
    finally:
        for timer in timers:
            timer.cancel()
            timer.join()
        for proc in processes:
            proc.kill()
            proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()


@pytest.mark.parametrize("readable", [False, True])
def test_3157_unverified_existing_gerp_track_must_be_readable(
    tmp_path, readable, caplog
):
    pybigwig = pytest.importorskip("pyBigWig")
    from wgsextract_cli.core.bigwig_resources import download_gerp

    target = tmp_path / "downloads" / "gerp_hg19.bw"
    target.parent.mkdir()
    if readable:
        with pybigwig.open(str(target), "w") as track:
            track.addHeader([("chr1", 100)])
            track.addEntries("chr1", 0, values=[1.0], span=1, step=1)
    else:
        target.touch()
    with network_options("off", allow_large=False):
        assert download_gerp(str(tmp_path), build="hg19") is readable
    assert target.exists()
    if not readable:
        assert "Move" in caplog.text and "aside and rerun" in caplog.text
        assert str(target) in caplog.text


def test_3157_missing_pybigwig_does_not_advise_moving_existing_track(
    tmp_path, monkeypatch, caplog
):
    from wgsextract_cli.core.bigwig_resources import download_gerp

    target = tmp_path / "downloads" / "gerp_hg19.bw"
    target.parent.mkdir()
    target.write_bytes(b"preserve this track")
    monkeypatch.setitem(sys.modules, "pyBigWig", None)
    with network_options("off", allow_large=False):
        assert download_gerp(str(tmp_path), build="hg19") is False
    assert "needs the pyBigWig Python package" in caplog.text
    assert "Move" not in caplog.text
    assert "aside" not in caplog.text
    assert target.read_bytes() == b"preserve this track"
