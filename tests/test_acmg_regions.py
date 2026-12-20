"""Use real fastVEP to verify that region tracks change ACMG evidence."""

import json
import os
import shutil
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.acmg_test_helpers import copy_built_acmg_library, put_fastvep_on_path
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib
from tests.test_ref_acmg_data import (
    FIXTURES,
    _acmg,
    _acmg_run,
    _build_library_template,
    _params,
    _write,
    needs_fastvep,
)
from tests.test_ref_acmg_data import library as library
from tests.test_ref_acmg_data import publishers as publishers
from tests.tool_version_cache import (
    install_tool_version_cache,
)
from tests.tool_version_cache import (
    reuse_tool_versions as reuse_tool_versions,
)
from tests.vep_pgs_helpers import bgzip_index_fast
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _install_guarded_fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install fast_htslib_queries for real bcftools/tabix queries while bypassing
    --version probes and non-htslib tools, and filtering pid <= 0 at terminate_trees."""
    from wgsextract_cli.core import utils as core_utils

    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
    for mod in list(sys.modules.values()):
        if getattr(mod, "terminate_trees", None) is real_terminate:
            monkeypatch.setattr(mod, "terminate_trees", _safe_terminate)

    allowed_exes: set[Path] = set()
    for tool_name in ("bcftools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and Path(configured).is_file():
            with suppress(OSError):
                allowed_exes.add(Path(configured).resolve())
    if not allowed_exes:
        return

    real_spawn = process_registry.ProcessRegistry.spawn

    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            not isinstance(cmd, (list, tuple))
            or len(cmd) < 2
            or kwargs.get("shell")
            or "--version" in cmd[1:]
        ):
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        exe = str(cmd[0])
        if kwargs.get("env") is not None and not Path(exe).is_absolute():
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        candidate = (
            exe
            if Path(exe).is_absolute() and Path(exe).is_file()
            else shutil.which(exe)
        )
        if not candidate:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        if resolved not in allowed_exes:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        return fast_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)


@pytest.fixture(autouse=True)
def _fast_acmg_env(monkeypatch: pytest.MonkeyPatch) -> None:
    put_fastvep_on_path(monkeypatch)
    _install_guarded_fast_htslib(monkeypatch)


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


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


def _rebase_acmg_metadata(lib_dir: Path, old_root: Path, new_root: Path) -> None:
    """Rebase recorded staging paths in decoded ACMG JSON files before atomic rename."""
    replacements = [
        (str(old_root.resolve()), str(new_root.resolve())),
        (str(old_root), str(new_root)),
    ]
    manifest = lib_dir / "downloads" / "acmg" / "sa" / "acmg_data.json"
    if manifest.is_file():
        loaded = json.loads(manifest.read_text(encoding="utf-8"))
        manifest.write_text(
            json.dumps(_rewrite_json_strings(loaded, replacements), indent=1),
            encoding="utf-8",
        )
    for download_meta in lib_dir.rglob("*.download.json"):
        loaded = json.loads(download_meta.read_text(encoding="utf-8"))
        download_meta.write_text(
            json.dumps(_rewrite_json_strings(loaded, replacements), indent=1),
            encoding="utf-8",
        )


@pytest.fixture(scope="module")
def _library_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, str]:
    """Session-local atomic pre-built ACMG library template shared across xdist workers."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "acmg-regions")
    root = cache_dir / "library-template"
    meta_path = root / "meta.json"
    complete = root / "complete"
    if not complete.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"library-template.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not complete.is_file():
                _clear_path(root)
                _clear_path(staging)
                staging.mkdir(parents=True)
                try:
                    with pytest.MonkeyPatch.context() as mp:
                        put_fastvep_on_path(mp)
                        install_tool_version_cache(mp)
                        _install_guarded_fast_htslib(mp)
                        tpl_lib, _tpl_spliceai, tpl_url = _build_library_template(
                            staging, site_data="library"
                        )
                    _rebase_acmg_metadata(tpl_lib, staging, root)
                    (staging / "meta.json").write_text(
                        json.dumps({"template_url": tpl_url}), encoding="utf-8"
                    )
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    _clear_path(staging)
                    raise
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    return root / "lib", root / "spliceai.vcf.gz", str(meta["template_url"])


def test_1458_acmg_data_requires_opt_in_even_for_remote_size_probes(
    publishers, library
):
    preview = api.data.get(_params(library, dry_run=True))
    assert "UCSC RepeatMasker" in preview.text
    result = api.data.check(
        api.DataCheckParams(
            dataset="acmg-data",
            ref=library[0],
            chromosomes="chr1",
            spliceai_file=library[1],
        ),
        check=False,
    )
    assert result.exit_code != 0 and result.error
    assert (
        "RepeatMasker" in result.error.message
        and "data get acmg-data" in result.error.message
    )
    assert publishers.requests == []


@needs_fastvep
@pytest.mark.parametrize("site_data", ["library", "per-run"])
def test_1458_bp3_and_region_flags_reach_fastvep(
    publishers, library, tmp_path, site_data, _library_template
):
    lib, spliceai = library
    if site_data == "library":
        tpl_lib, tpl_spliceai, tpl_url = _library_template
        copy_built_acmg_library(
            tpl_lib,
            tpl_spliceai,
            lib,
            spliceai,
            template_url=tpl_url,
            dest_url=publishers.url_for(""),
        )
    else:
        api.data.get(_params(library, site_data=site_data))
    template = (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8")
    extra = (
        "1\t1023\t.\tTGTG\tT\t50\tPASS\t.\tGT\t0/1\n"
        "1\t1050\t.\tATAA\tA\t50\tPASS\t.\tGT\t0/1\n"
        "1\t1119\t.\tAC\tA\t50\tPASS\t.\tGT\t0/1\n"
        "1\t1120\t.\tC\tG\t50\tPASS\t.\tGT\t0/1\n"
        "1\t1121\t.\tC\tG\t50\tPASS\t.\tGT\t0/1\n"
        "1\t1130\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
    )
    vcf = Path(
        bgzip_index_fast(
            _write(
                tmp_path / "regions.vcf",
                template.replace("1\t1150\t", extra + "1\t1150\t"),
            )
        )
    )
    result = _acmg_run(lib, vcf, tmp_path / "out", site_data=site_data)
    assert result.exit_code == 0, result.error

    calls = _acmg(tmp_path / "out" / "acmg_annotated.vcf.gz")
    criteria = {
        pos: set(info["ACMG_CRITERIA"].split("&")) for pos, info in calls.items()
    }
    assert "BP3" in criteria[1023]
    assert "PM4" in criteria[1050]  # the outside record is also an in-frame indel
    assert "BP3" not in criteria[1050]  # interspersed Alu is not a simple repeat
    assert "BA1" in criteria[1119]  # REF crosses the LCR boundary, but POS is outside
    assert "BA1" not in criteria[1120]  # single-base LCR end is inclusive
    assert "BA1" in criteria[1121]
    assert "BA1" not in criteria[1130]  # BED segdup ends at 1-based position 1130
    assert "BA1" in criteria[1150]
    assert {
        pos: info["ACMG_GNOMAD_REGION"]
        for pos, info in calls.items()
        if "ACMG_GNOMAD_REGION" in info
    } == {1120: "lcr", 1130: "segdup"}
    assert result.details["gnomad_region_flags_not_evaluated"] == {}
    summary = json.loads(
        (tmp_path / "out" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert "BP3" not in summary["criteria_not_evaluated"]
    assert summary["gnomad_region_flags_not_evaluated"] == {}
    assert "PM2_Supporting" in summary["gnomad_region_flags_scope"]
    assert "acmg_gnomad_region_flags_not_evaluated" not in {
        w.code for w in result.warnings
    }


@needs_fastvep
def test_1458_restoring_the_same_track_does_not_stream_gnomad_again(
    publishers, library, monkeypatch, _library_template
):
    lib, spliceai = library
    tpl_lib, tpl_spliceai, tpl_url = _library_template
    copy_built_acmg_library(
        tpl_lib,
        tpl_spliceai,
        lib,
        spliceai,
        template_url=tpl_url,
        dest_url=publishers.url_for(""),
    )
    data = lib / "downloads" / "acmg" / "sa"
    index = data / "gnomad_lcr.bed.gz.tbi"
    index.unlink()
    # A track-index repair fits, but rebuilding all of the gnomAD work does not.
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=2_000_000))
    publishers.requests.clear()
    api.data.get(_params(library))
    assert index.is_file()
    assert publishers.gets() == []
