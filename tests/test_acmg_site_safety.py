"""Site-restricted ACMG regressions from the review of issue 629."""

import gzip
import hashlib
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
from tests.prepared_data import cacheable_tool
from tests.test_ref_acmg_data import (
    FIXTURES,
    GENE,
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
from wgsextract_cli import api
from wgsextract_cli.api.health import HealthAcmgParams
from wgsextract_cli.core import _acmg_data_plan, acmg_data
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib
_REPO_ROOT = Path(__file__).resolve().parents[1]
_ACMG_TEMPLATE_TOOLS = ("fastvep", "bcftools", "bgzip", "tabix", "samtools")


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _acmg_template_cache_key(tool_paths: list[str]) -> str:
    hasher = hashlib.sha256(b"acmg-site-per-run-v1\0")
    for source in (
        _REPO_ROOT / "pixi.lock",
        Path(__file__),
        _REPO_ROOT / "tests" / "test_ref_acmg_data.py",
        _REPO_ROOT / "tests" / "acmg_test_helpers.py",
        Path(acmg_data.__file__),
        Path(_acmg_data_plan.__file__),
    ):
        hasher.update(str(source.relative_to(_REPO_ROOT)).encode())
        hasher.update(b"\0")
        hasher.update(source.read_bytes())
        hasher.update(b"\0")
    for folder in (FIXTURES, GENE):
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            hasher.update(str(path.relative_to(_REPO_ROOT)).encode())
            hasher.update(b"\0")
            hasher.update(path.read_bytes())
            hasher.update(b"\0")
    for tool_path in tool_paths:
        hasher.update(Path(tool_path).read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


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
    with pytest.MonkeyPatch.context() as mp:
        put_fastvep_on_path(mp)
        install_tool_version_cache(mp)
        install_fast_htslib_queries(mp)
        tool_paths = [get_tool_path(name) for name in _ACMG_TEMPLATE_TOOLS]
        if not all(path and cacheable_tool(path) for path in tool_paths):
            return _build_library_template(
                tmp_path_factory.mktemp("acmg-site-per-run"), site_data="per-run"
            )
        resolved_tools = [str(path) for path in tool_paths]
        digest = _acmg_template_cache_key(resolved_tools)
        cache_dir = _REPO_ROOT / "out" / "test-fixtures"
        root = cache_dir / f"acmg-site-per-run-{digest}"
        sentinel = root / "complete"
        url_file = root / "template_url.txt"
        if sentinel.is_file() and url_file.is_file():
            return (
                root / "lib",
                root / "spliceai.vcf.gz",
                url_file.read_text(encoding="utf-8"),
            )
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"acmg-site-per-run-{digest}.staging.{os.getpid()}"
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
    assert "ref acmg-data" in result.error.message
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
    api.ref.acmg_data(_params(per_run_library, site_data="library"))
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
