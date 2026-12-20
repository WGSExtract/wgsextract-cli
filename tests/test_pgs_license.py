import gzip
import io
import json
import os
import shutil
import sys
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any
from urllib.response import addinfourl

import pytest

from tests import vep_pgs_helpers
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import bgzip_index_fast
from wgsextract_cli import api
from wgsextract_cli.core import _managed_popen, process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pgs import CURATED

FIXTURES = Path(__file__).parent / "fixtures" / "pgs"

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _resolve_tool_exe(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _resolve_cmd_exe(exe: str) -> Path | None:
    located = (
        exe if os.sep in exe or (os.altsep and os.altsep in exe) else shutil.which(exe)
    )
    if not located:
        return None
    try:
        return Path(located).resolve()
    except OSError:
        return None


@pytest.fixture(autouse=True)
def _fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Guard ``install_fast_htslib_queries`` with pre-resolved paths, ``--version``
    and non-htslib bypass, and ``pid <= 0`` filtering on all ``terminate_trees`` bindings."""
    htslib_exes = {
        exe
        for tool in ("bcftools", "tabix")
        if (exe := _resolve_tool_exe(tool)) is not None
    }
    if not htslib_exes:
        yield
        return

    real_terminate_trees = process_registry.terminate_trees

    def _safe_terminate_trees(processes: Any) -> None:
        real = [p for p in processes if getattr(p, "pid", 0) > 0]
        if real:
            real_terminate_trees(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(_managed_popen, "terminate_trees", _safe_terminate_trees)
    for mod in list(sys.modules.values()):
        if mod is None:
            continue
        mod_dict = getattr(mod, "__dict__", None)
        if (
            isinstance(mod_dict, dict)
            and mod_dict.get("terminate_trees") is real_terminate_trees
        ):
            monkeypatch.setattr(mod, "terminate_trees", _safe_terminate_trees)

    orig_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Any,
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if not kwargs.get("shell") and isinstance(cmd, (list, tuple)) and len(cmd) >= 2:
            cmd_list = [str(part) for part in cmd]
            exe = cmd_list[0]
            if kwargs.get("env") is not None and not os.path.isabs(exe):
                return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            args = cmd_list[1:]
            if args != ["--version"]:
                resolved = _resolve_cmd_exe(exe)
                if resolved is not None and resolved in htslib_exes:
                    return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return orig_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)
    try:
        yield
    finally:
        for mod in list(sys.modules.values()):
            if mod is None:
                continue
            mod_dict = getattr(mod, "__dict__", None)
            if (
                isinstance(mod_dict, dict)
                and mod_dict.get("terminate_trees") is _safe_terminate_trees
            ):
                mod_dict["terminate_trees"] = real_terminate_trees


def _can_bgzip_index() -> bool:
    return vep_pgs_helpers._pysam is not None or (
        bool(get_tool_path("bgzip")) and bool(get_tool_path("tabix"))
    )


@pytest.fixture(scope="module")
def _indexed_sample_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path] | None:
    if not _can_bgzip_index():
        return None
    cache_dir = shared_basetemp_cache(tmp_path_factory, "pgs-license-sample")
    entry = cache_dir / "sample-v1"
    target = entry / "sample.vcf.gz"
    index = entry / "sample.vcf.gz.tbi"
    complete = entry / "complete"
    if complete.is_file() and target.is_file() and index.is_file():
        return target, index
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if complete.is_file() and target.is_file() and index.is_file():
            return target, index
        staging = cache_dir / f"sample-v1.{os.getpid()}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            plain = staging / "sample.vcf"
            shutil.copy2(FIXTURES / "sample.vcf", plain)
            bgzip_index_fast(plain, staging / "sample.vcf.gz")
            (staging / "complete").touch()
            if entry.exists():
                shutil.rmtree(entry)
            staging.rename(entry)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return target, index


@pytest.fixture
def _sample_input(
    tmp_path: Path, _indexed_sample_template: tuple[Path, Path] | None
) -> Path:
    if _indexed_sample_template is None:
        return FIXTURES / "sample.vcf"
    cached_vcf, cached_tbi = _indexed_sample_template
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    local_vcf = input_dir / cached_vcf.name
    shutil.copy2(cached_vcf, local_vcf)
    shutil.copy2(cached_tbi, input_dir / cached_tbi.name)
    return local_vcf


@cache
def _scoring_payload(pgs_id: str) -> bytes:
    return gzip.compress(
        (
            f"#pgs_id={pgs_id}\n"
            + (FIXTURES / "additive.txt").read_text(encoding="utf-8")
        ).encode()
    )


@pytest.mark.parametrize(
    ("license", "restricted"),
    [
        ("Freely available to the academic community for research use.", True),
        ("Creative Commons Attribution-NonCommercial 4.0 (CC BY-NC 4.0).", True),
        ("Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0)", True),
        ("CC BY 4.0. Commercial use needs the authors' permission.", True),
        ("Creative Commons Attribution 4.0 International (CC BY 4.0).", False),
        ("Creative Commons Attribution 4.0 (CC BY 4.0)", False),
        ("CC-BY-4.0", False),
        (
            "PGS obtained from the Catalog should be cited appropriately, and used "
            "in accordance with any licensing restrictions set by the authors.",
            False,
        ),
    ],
)
def test_864_1165_trait_warns_only_of_restrictive_author_licences(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _sample_input: Path,
    license: str,
    restricted: bool,
) -> None:
    """#864: --trait bmi's PGS000027 is academic-only, but only its licence
    field said so. #1165: its replacement's CC BY 4.0, however the Catalog
    spells it, only asks for the citation the result carries, so it isn't
    reported as restricted; any further terms still are."""

    pgs_id = CURATED["bmi"]
    url = f"https://ftp.ebi.ac.uk/pub/databases/spot/pgs/scores/{pgs_id}/h.txt.gz"
    payloads = {
        f"https://www.pgscatalog.org/rest/score/{pgs_id}/": json.dumps(
            {
                "ftp_harmonized_scoring_files": {"GRCh38": {"positions": url}},
                "license": license,
            }
        ).encode(),
        url: _scoring_payload(pgs_id),
    }

    def response(address: str, **kwargs: object) -> addinfourl:
        payload = payloads[address]
        return addinfourl(
            io.BytesIO(payload), {"Content-Length": str(len(payload))}, address
        )

    monkeypatch.setattr("wgsextract_cli.core.pgs.http_response", response)
    result = api.health.pgs(
        api.HealthPgsParams(
            input=_sample_input,
            build="GRCh38",
            trait="bmi",
            outdir=tmp_path,
            download=True,
        )
    )
    warned = [w for w in result.warnings if w.code == "pgs_license_restricted"]
    assert [w.details["license"] for w in warned] == ([license] if restricted else [])
