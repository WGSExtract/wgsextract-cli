"""Site-restricted ACMG regressions from the review of issue 629."""

import gzip
import json
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from tests.acmg_test_helpers import put_fastvep_on_path
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.test_ref_acmg_data import (
    FIXTURES,
    _acmg,
    _acmg_run,
    _build_library_template,
    _input,
    _manifest,
    _params,
    _sa,
    _seed_library,
    _write,
    needs_fastvep,
)
from tests.test_ref_acmg_data import library as library
from tests.test_ref_acmg_data import publishers as publishers
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.api.health import HealthAcmgParams
from wgsextract_cli.core import acmg_data
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _replace_prefix(
    value: object, old_resolved: str, old_raw: str, new_resolved: str, new_raw: str
) -> object:
    if isinstance(value, str):
        return value.replace(old_resolved, new_resolved).replace(old_raw, new_raw)
    if isinstance(value, list):
        return [
            _replace_prefix(item, old_resolved, old_raw, new_resolved, new_raw)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            k: _replace_prefix(v, old_resolved, old_raw, new_resolved, new_raw)
            for k, v in value.items()
        }
    return value


@pytest.fixture(autouse=True)
def _fastvep_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    put_fastvep_on_path(monkeypatch)
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


@pytest.fixture(scope="module")
def _per_run_template(tmp_path_factory: pytest.TempPathFactory):
    """Build the read-only per-run ACMG template once per pytest session,
    shared atomically across xdist workers under ``basetemp``."""
    with pytest.MonkeyPatch.context() as mp:
        put_fastvep_on_path(mp)
        install_tool_version_cache(mp)
        install_fast_htslib_queries(mp)
        cache_dir = shared_basetemp_cache(tmp_path_factory, "acmg-site-per-run")
        root = cache_dir / "template"
        sentinel = root / "complete"
        url_file = root / "template_url.txt"
        if sentinel.is_file() and url_file.is_file():
            return (
                root / "lib",
                root / "spliceai.vcf.gz",
                url_file.read_text(encoding="utf-8"),
            )
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"template.staging.{os.getpid()}"
        with build_lock(str(root) + ".lock"):
            if not (sentinel.is_file() and url_file.is_file()):
                _clear_path(root)
                _clear_path(staging)
                staging.mkdir(parents=True)
                try:
                    tpl_lib, tpl_spliceai, tpl_url = _build_library_template(
                        staging, site_data="per-run"
                    )
                    assert tpl_spliceai is not None
                    (staging / "template_url.txt").write_text(tpl_url, encoding="utf-8")
                    # Rebase staging paths in JSON metadata to the final cache root before rename.
                    old_resolved, new_resolved = (
                        str(staging.resolve()),
                        str(root.resolve()),
                    )
                    old_raw, new_raw = str(staging), str(root)
                    for meta in (
                        tpl_lib / "downloads" / "acmg" / "sa" / acmg_data.MANIFEST,
                        *tpl_lib.rglob("*.download.json"),
                    ):
                        if meta.is_file():
                            loaded = json.loads(meta.read_text(encoding="utf-8"))
                            rewritten = _replace_prefix(
                                loaded, old_resolved, old_raw, new_resolved, new_raw
                            )
                            meta.write_text(
                                json.dumps(rewritten, indent=1), encoding="utf-8"
                            )
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    _clear_path(staging)
                    raise
        return (
            root / "lib",
            root / "spliceai.vcf.gz",
            url_file.read_text(encoding="utf-8"),
        )


@pytest.fixture
def per_run_library(publishers, library, _per_run_template):
    _seed_library(_per_run_template, library, publishers)
    return library


@needs_fastvep
@pytest.mark.parametrize("mode", [None, "auto", "library"])
def test_629_default_and_auto_are_offline_without_site_databases(
    publishers, per_run_library, tmp_path, mode
):
    lib, _ = per_run_library
    vcf = _input(tmp_path)
    before = len(publishers.requests)
    extra = {"site_data": mode} if mode else {}
    result = api.health.acmg(
        HealthAcmgParams(
            research_acmg=True,
            input=vcf,
            ref=lib / "genomes" / "genome.fa",
            outdir=tmp_path / "offline",
            **extra,
        ),
        check=False,
    )
    assert result.exit_code == 1
    assert "data get acmg-data" in result.error.message
    assert "--site-data per-run" in result.error.message
    assert len(publishers.requests) == before


@needs_fastvep
def test_629_missing_library_source_refuses_before_remote_reads(
    publishers, per_run_library, tmp_path
):
    lib, _ = per_run_library
    for path in _sa(per_run_library).glob("revel*"):
        path.unlink()
    before = len(publishers.requests)
    result = _acmg_run(lib, _input(tmp_path), tmp_path / "out", "per-run")
    assert result.exit_code == 1
    assert "REVEL" in result.error.message
    assert len(publishers.requests) == before


def test_629_manifest_update_never_follows_predictable_partial_symlink(tmp_path):
    sa, outside = tmp_path / "sa", tmp_path / "outside"
    sa.mkdir()
    outside.write_text("unchanged", encoding="utf-8")
    (sa / f"{acmg_data.MANIFEST}.partial").symlink_to(outside)
    acmg_data.record_site_data(sa, "per-run")
    assert outside.read_text(encoding="utf-8") == "unchanged"
    assert (
        json.loads((sa / acmg_data.MANIFEST).read_text(encoding="utf-8"))["site_data"]
        == "per-run"
    )


@needs_fastvep
def test_629_normalization_skips_contigs_missing_from_reference(
    publishers, per_run_library, tmp_path
):
    lib, _ = per_run_library
    vcf = _input(tmp_path)
    plain = gzip.decompress(vcf.read_bytes()).decode()
    plain = (
        plain.replace("#CHROM", "##contig=<ID=decoy,length=100>\n#CHROM")
        + "decoy\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
    )
    extra = Path(fast_bgzip_index_text(tmp_path / "decoy.vcf.gz", plain))
    result = _acmg_run(lib, extra, tmp_path / "out", "per-run")
    assert result.exit_code == 0, result.error
    assert "acmg_contigs_not_classified" in {w.code for w in result.warnings}
    assert _acmg(tmp_path / "out" / "acmg_annotated.vcf.gz")[10] == {}


@needs_fastvep
def test_629_shared_cache_is_readable_without_timestamp_permission(
    publishers, per_run_library, tmp_path, monkeypatch
):
    import os

    lib, _ = per_run_library
    vcf = _input(tmp_path)
    assert _acmg_run(lib, vcf, tmp_path / "first", "per-run").exit_code == 0
    original = os.utime

    def deny_cache_touch(path, *args, **kwargs):
        if Path(path).parent == _sa(per_run_library) / "sites":
            raise PermissionError("cache entry belongs to another user")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", deny_cache_touch)
    before = len(publishers.gets())
    result = _acmg_run(lib, vcf, tmp_path / "again", "per-run")
    assert result.exit_code == 0, result.error
    assert len(publishers.gets()) == before
    assert _acmg(tmp_path / "again" / "acmg_annotated.vcf.gz") == _acmg(
        tmp_path / "first" / "acmg_annotated.vcf.gz"
    )


@needs_fastvep
def test_629_custom_spliceai_is_preserved_and_missing_source_never_substituted(
    publishers, per_run_library, tmp_path
):
    lib, spliceai = per_run_library
    assert _manifest(per_run_library)["spliceai_file"] == str(spliceai.resolve())
    vcf = _input(tmp_path)
    result = _acmg_run(lib, vcf, tmp_path / "first", "per-run")
    assert result.exit_code == 0, result.error
    summary = json.loads(
        (tmp_path / "first" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["site_data"]["per_run"]["spliceai"]["chr1"]["location"] == str(
        spliceai
    )
    spliceai.unlink()
    result = _acmg_run(lib, vcf, tmp_path / "missing", "per-run")
    assert result.exit_code == 1
    assert "chosen SpliceAI" in result.error.message
    assert "spliceai.vcf.gz" not in publishers.paths


@needs_fastvep
def test_1507_dense_and_sparse_local_sites_build_the_same_spliceai_database(
    library: tuple[Path, Path], tmp_path: Path
) -> None:
    import numpy as np

    from wgsextract_cli.core.acmg_sites import build_databases

    lib, spliceai = library
    sa_dir = tmp_path / "sa"
    acmg_data.record_site_data(sa_dir, "per-run", spliceai)
    outputs = []
    for name, spans in (
        ("dense", [(pos, pos) for pos in range(750, 1250, 2)]),
        ("sparse", [(1014, 1014)]),
    ):
        (found,) = build_databases(
            {"spliceai": ["1"]},
            {"1": np.array(spans)},
            str(lib),
            tmp_path / name,
            connections=1,
            sa_dir=sa_dir,
        )
        assert found.meta["records"] == 1 and not found.meta["first_record_added"]
        assert found.meta.get("local_sweep", False) == (name == "dense")
        outputs.append({p.name: p.read_bytes() for p in found.paths})
    assert outputs[0] == outputs[1]


@needs_fastvep
def test_629_spliceai_coverage_cannot_be_satisfied_by_another_chromosome(
    publishers, per_run_library, tmp_path
):
    lib, _ = per_run_library
    api.data.get(_params(per_run_library, site_data="library"))
    spliceai = _write(
        tmp_path / "chr2.vcf",
        (FIXTURES / "spliceai.vcf")
        .read_text(encoding="utf-8")
        .replace("\n1\t", "\n2\t"),
    )
    for path in _sa(per_run_library).glob("spliceai*"):
        path.unlink()
    run_command(
        [
            get_tool_path("fastvep"),
            "sa-build",
            "--source",
            "spliceai",
            "-i",
            str(spliceai),
            "-o",
            str(_sa(per_run_library) / "spliceai_chr2"),
            "--assembly",
            "GRCh38",
            "--no-progress",
        ],
        capture_output=True,
    )
    result = _acmg_run(lib, _input(tmp_path), tmp_path / "out")
    assert result.exit_code == 1
    assert "SpliceAI holds nothing of 1" in result.error.message
    assert not (tmp_path / "out" / "acmg_annotated.vcf.gz").exists()


@needs_fastvep
def test_629_concurrent_cache_builds_publish_without_deleting_the_winner(
    publishers, tmp_path, monkeypatch
):
    import os

    import numpy as np

    from wgsextract_cli.core.acmg_sites import build_databases
    from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor

    cache = tmp_path / "sites"
    barrier = threading.Barrier(2)
    original = os.replace

    def publish(source, destination, *args, **kwargs):
        if Path(source).is_dir() and Path(destination).parent == cache:
            barrier.wait(timeout=15)
        return original(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "replace", publish)
    with ContextThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                build_databases,
                {"gnomad": ["1"]},
                {"1": np.array([[1149, 1151]])},
                None,
                cache,
                1,
            )
            for _ in range(2)
        ]
        results = [f.result() for f in futures]
    assert results[0][0].folder == results[1][0].folder
    assert results[0][0].paths[0].read_bytes() == results[1][0].paths[0].read_bytes()
    assert len(list(cache.iterdir())) == 1


@needs_fastvep
def test_629_spliceai_failure_promptly_cancels_the_other_source(
    publishers, tmp_path, monkeypatch
):
    import numpy as np

    from wgsextract_cli.core import acmg_sites, tabix_sites
    from wgsextract_cli.core.utils import WGSExtractError

    reading = threading.Event()
    original_read, original_open = tabix_sites.ByteSource.read, tabix_sites.urlopen

    def wait_for_cancellation(source, start, end):
        if "/gnomad/" in source.location:
            reading.set()
            deadline = time.monotonic() + 5
            while not source.cancel.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not source.cancel.is_set():
                raise WGSExtractError("other source was not promptly cancelled")
        return original_read(source, start, end)

    def missing_spliceai(request, *args, **kwargs):
        if request.full_url.endswith("/spliceai.vcf.gz"):
            assert reading.wait(5)
        return original_open(request, *args, **kwargs)

    publishers.statuses["spliceai.vcf.gz"] = 404
    monkeypatch.setattr(tabix_sites.ByteSource, "read", wait_for_cancellation)
    monkeypatch.setattr(tabix_sites, "urlopen", missing_spliceai)
    with pytest.raises(WGSExtractError, match="SpliceAI"):
        acmg_sites.build_databases(
            {"gnomad": ["1"], "spliceai": ["1"]},
            {"1": np.array([[1149, 1151]])},
            None,
            tmp_path / "sites",
            1,
        )


def test_2181_acmg_remove_preserves_unrelated_siblings_and_rejects_chromosomes(
    tmp_path: Path,
) -> None:
    """#2181 P0: removing acmg-data deletes only ACMG-owned assets and rejects --chromosomes."""
    from wgsextract_cli import api
    from wgsextract_cli.api.data import DataRemoveParams
    from wgsextract_cli.core.acmg_sites import META as SITE_CACHE_META
    from wgsextract_cli.core.utils import WGSExtractError

    lib = tmp_path / "lib"
    acmg_dir = acmg_data.folder(lib)
    (acmg_dir / "sources").mkdir(parents=True)
    (acmg_dir / "sources" / "clinvar.vcf.gz").write_bytes(b"src")
    (acmg_dir / "Homo_sapiens.GRCh38.116.gff3.gz").write_bytes(b"gff3")
    (acmg_dir / "acmg_data.manifest.json").write_text("{}", encoding="utf-8")

    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-delete", encoding="utf-8")

    shared_sa = tmp_path / "shared_sa"
    shared_sa.mkdir()
    (shared_sa / "clinvar.osa").write_bytes(b"owned-db")
    (shared_sa / "clinvar.osa.idx").write_bytes(b"owned-idx")
    (shared_sa / "gnomad_lcr.bed.gz").write_bytes(b"lcr")
    (shared_sa / "gnomad_lcr.bed.gz.tbi").write_bytes(b"tbi")
    (shared_sa / ".building").mkdir()
    (shared_sa / ".building" / "chr22.phyloP100way.wigFix.gz.partial").write_bytes(
        b"stage"
    )
    site_entry = shared_sa / acmg_data.SITES_CACHE / "entry1"
    site_entry.mkdir(parents=True)
    (site_entry / SITE_CACHE_META).write_text("{}", encoding="utf-8")
    (site_entry / "gnomad.osa").write_bytes(b"site-db")
    unrelated_site = shared_sa / acmg_data.SITES_CACHE / "unrelated_dir"
    unrelated_site.mkdir(parents=True)
    (unrelated_site / "keep.txt").write_text("keep-site", encoding="utf-8")
    (shared_sa / acmg_data.MANIFEST).write_text(
        json.dumps(
            {
                "databases": {
                    "custom": {"file": "custom_from_manifest.osa"},
                    "dir_entry": {"file": "unrelated_dir"},
                    "escape": {"file": "../outside.txt"},
                }
            }
        ),
        encoding="utf-8",
    )

    keep_file = shared_sa / "keep.txt"
    keep_file.write_text("important", encoding="utf-8")
    other_db = shared_sa / "other_tool.osa"
    other_db.write_bytes(b"other")
    unrecognized_manifest_db = shared_sa / "custom_from_manifest.osa"
    unrecognized_manifest_db.write_bytes(b"manifest-unrecognized")
    unrelated_dir = shared_sa / "unrelated_dir"
    unrelated_dir.mkdir()
    (unrelated_dir / "note.txt").write_text("note", encoding="utf-8")

    with pytest.raises(WGSExtractError, match="--chromosomes"):
        DataRemoveParams(
            dataset="acmg-data", ref=lib, sa_dir=shared_sa, chromosomes="chr22"
        )

    result = api.data.remove(
        DataRemoveParams(dataset="acmg-data", ref=lib, sa_dir=shared_sa)
    )
    assert result.exit_code == 0, result.error

    # All owned ACMG assets are deleted.
    assert not acmg_dir.exists()
    assert not (shared_sa / acmg_data.MANIFEST).exists()
    assert not (shared_sa / "clinvar.osa").exists()
    assert not (shared_sa / "clinvar.osa.idx").exists()
    assert not (shared_sa / "gnomad_lcr.bed.gz").exists()
    assert not (shared_sa / "gnomad_lcr.bed.gz.tbi").exists()
    assert not (shared_sa / ".building").exists()
    assert not site_entry.exists()

    # Unrelated siblings (including manifest-named dirs/unrecognized files) and outside paths survive intact.
    assert shared_sa.is_dir()
    assert keep_file.read_text(encoding="utf-8") == "important"
    assert other_db.read_bytes() == b"other"
    assert unrecognized_manifest_db.read_bytes() == b"manifest-unrecognized"
    assert (unrelated_dir / "note.txt").read_text(encoding="utf-8") == "note"
    assert (unrelated_site / "keep.txt").read_text(encoding="utf-8") == "keep-site"
    assert outside.read_text(encoding="utf-8") == "do-not-delete"

    # A dedicated sa_dir holding only ACMG assets is removed once empty.
    dedicated_sa = tmp_path / "dedicated_sa"
    dedicated_sa.mkdir()
    (dedicated_sa / "clinvar.osa").write_bytes(b"owned")
    (dedicated_sa / acmg_data.MANIFEST).write_text("{}", encoding="utf-8")
    res_dedicated = api.data.remove(
        DataRemoveParams(dataset="acmg-data", ref=lib, sa_dir=dedicated_sa)
    )
    assert res_dedicated.exit_code == 0, res_dedicated.error
    assert not dedicated_sa.exists()


def test_2181_acmg_remove_never_deletes_manifest_dirs_symlinks_or_shared_subfolders(
    tmp_path: Path,
) -> None:
    """#2181 P0 round-2: ACMG removal ignores manifest dirs, symlinks, and unrelated files in sources/sites."""
    from wgsextract_cli import api
    from wgsextract_cli.api.data import DataRemoveParams
    from wgsextract_cli.core.acmg_sites import META as SITE_CACHE_META

    lib = tmp_path / "lib"
    acmg_dir = acmg_data.folder(lib)
    sources_dir = acmg_dir / "sources"
    sources_dir.mkdir(parents=True)
    (sources_dir / "clinvar_20261108.vcf.gz").write_bytes(b"owned-src")
    sources_keep = sources_dir / "user_notes.txt"
    sources_keep.write_text("keep-source-sibling", encoding="utf-8")
    (acmg_dir / "Homo_sapiens.GRCh38.116.gff3.gz").write_bytes(b"gff3")

    sa_dir = tmp_path / "sa"
    sa_dir.mkdir()
    unrelated_dir = sa_dir / "unrelated_dir"
    unrelated_dir.mkdir()
    unrelated_file = unrelated_dir / "important.txt"
    unrelated_file.write_text("must-survive", encoding="utf-8")

    symlink_target = tmp_path / "external_clinvar.osa"
    symlink_target.write_bytes(b"external-target")
    clinvar_link = sa_dir / "clinvar.osa"
    try:
        clinvar_link.symlink_to(symlink_target)
    except OSError:
        pytest.skip("symlinks are unavailable")

    site_entry = sa_dir / acmg_data.SITES_CACHE / "gnomad_chr22_abc123"
    site_entry.mkdir(parents=True)
    (site_entry / SITE_CACHE_META).write_text("{}", encoding="utf-8")
    (site_entry / "gnomad_chr22.osa").write_bytes(b"site-db")
    site_keep = site_entry / "custom_keep.txt"
    site_keep.write_text("keep-in-site-entry", encoding="utf-8")

    (sa_dir / acmg_data.MANIFEST).write_text(
        json.dumps(
            {
                "databases": {
                    "dir_attack": {"file": "unrelated_dir"},
                    "symlink_db": {"file": "clinvar.osa"},
                }
            }
        ),
        encoding="utf-8",
    )

    result = api.data.remove(
        DataRemoveParams(dataset="acmg-data", ref=lib, sa_dir=sa_dir)
    )
    assert result.exit_code == 0, result.error

    # Recognized regular owned files are deleted.
    assert not (sources_dir / "clinvar_20261108.vcf.gz").exists()
    assert not (acmg_dir / "Homo_sapiens.GRCh38.116.gff3.gz").exists()
    assert not (sa_dir / acmg_data.MANIFEST).exists()
    assert not (site_entry / SITE_CACHE_META).exists()
    assert not (site_entry / "gnomad_chr22.osa").exists()

    # Manifest-referenced directory, symlink named clinvar.osa, and unrelated
    # files inside sources/ and sites/ all survive and prevent rmdir.
    assert unrelated_dir.is_dir()
    assert unrelated_file.read_text(encoding="utf-8") == "must-survive"
    assert clinvar_link.is_symlink()
    assert symlink_target.read_bytes() == b"external-target"
    assert sources_dir.is_dir()
    assert sources_keep.read_text(encoding="utf-8") == "keep-source-sibling"
    assert acmg_dir.is_dir()
    assert site_entry.is_dir()
    assert site_keep.read_text(encoding="utf-8") == "keep-in-site-entry"
    assert (sa_dir / acmg_data.SITES_CACHE).is_dir()
    assert sa_dir.is_dir()


def test_2181_acmg_check_is_strictly_non_mutating(tmp_path: Path) -> None:
    """#2181 P1: data check acmg-data must never modify acmg_data.json."""
    from wgsextract_cli import api
    from wgsextract_cli.api.data import DataCheckParams
    from wgsextract_cli.core.acmg_regions import REGION_FLAGS, region_name

    lib = tmp_path / "lib"
    acmg_dir = acmg_data.folder(lib)
    acmg_dir.mkdir(parents=True)
    gff3 = acmg_dir / "Homo_sapiens.GRCh38.116.gff3.gz"
    gff3.write_bytes(b"gff3")
    sa_dir = tmp_path / "sa"
    sa_dir.mkdir()
    spliceai = tmp_path / "custom_spliceai.vcf.gz"
    spliceai.write_bytes(b"vcf")

    databases: dict[str, dict[str, object]] = {}
    for source in acmg_data.SOURCES:
        if source.key in acmg_data.PER_RUN:
            continue
        if source.key in REGION_FLAGS:
            bed = sa_dir / region_name(source.key)
            tbi = sa_dir / f"{bed.name}.tbi"
            bed.write_bytes(b"bed")
            tbi.write_bytes(b"tbi")
            databases[source.key] = {
                "source": source.key,
                "file": bed.name,
                "bytes": bed.stat().st_size,
                "index_bytes": tbi.stat().st_size,
                "sha256": "0" * 64,
            }
        elif not source.per_chromosome:
            db = sa_dir / f"{source.key}.osa"
            db.write_bytes(b"db")
            databases[source.key] = {
                "source": source.key,
                "file": db.name,
                "bytes": db.stat().st_size,
            }
        else:
            name = f"{source.key}_chr22"
            db = sa_dir / f"{name}.osa"
            db.write_bytes(b"db")
            databases[name] = {
                "source": source.key,
                "chromosome": "chr22",
                "file": db.name,
                "bytes": db.stat().st_size,
            }

    manifest_path = sa_dir / acmg_data.MANIFEST
    manifest_path.write_text(
        json.dumps(
            {
                "format": 1,
                "site_data": "library",
                "gff3": {"file": str(gff3), "bytes": gff3.stat().st_size},
                "databases": databases,
            }
        ),
        encoding="utf-8",
    )
    before = manifest_path.read_bytes()

    result = api.data.check(
        DataCheckParams(
            dataset="acmg-data",
            ref=lib,
            sa_dir=sa_dir,
            chromosomes="chr22",
            site_data="per-run",
            spliceai_file=spliceai,
        )
    )
    assert result.exit_code == 0, result.error
    assert manifest_path.read_bytes() == before


def test_3157_fill_drains_verbose_compressor_diagnostics(tmp_path, monkeypatch):
    import subprocess
    import sys
    from types import SimpleNamespace

    import numpy as np

    from wgsextract_cli.core import acmg_sites
    from wgsextract_cli.core.utils import WGSExtractError

    processes = []
    timers = []

    def launch(argv, **kwargs):
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('diagnostic\\n' * 65536); "
                "sys.stderr.flush(); sys.stdin.buffer.read(); "
                "sys.stderr.write('compressor failed'); sys.exit(1)",
            ],
            **kwargs,
        )
        processes.append(proc)
        timer = threading.Timer(5, proc.kill)
        timer.start()
        timers.append(timer)
        return proc

    monkeypatch.setattr(acmg_sites, "popen", launch)
    file = SimpleNamespace(
        header=lambda: b"##fileformat=VCFv4.2\n",
        local_sweeps=0,
        records_at=lambda *args, **kwargs: kwargs["on_group"]([b"x" * 262144]),
    )
    try:
        with pytest.raises(WGSExtractError, match="compressor failed"):
            acmg_sites._fill(
                tmp_path,
                "gnomad",
                "chr1",
                file,
                "chr1",
                np.array([[1, 2]]),
                1,
                None,
                None,
                {},
            )
    finally:
        for timer in timers:
            timer.cancel()
            timer.join()
        for proc in processes:
            proc.kill()
            proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
