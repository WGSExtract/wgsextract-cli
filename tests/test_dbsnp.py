"""Tests for NCBI dbSNP common rsIDs download, SQLite lookup index, status and delete."""

from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.htslib_helpers import needs_htslib
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core import dbsnp
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL

_SAMPLE_VCF = (
    "##fileformat=VCFv4.0\n"
    "##source=dbSNP\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "1\t10177\trs367896724\tA\tAC\t.\t.\tCOMMON=1\n"
    "1\t13116\trs62635286;rs999999999\tT\tG\t.\t.\tCOMMON=1\n"
    "19\t44908684\trs429358\tT\tC\t.\t.\tCOMMON=1\n"
    "X\t154032200\trs123456\tG\tA\t.\t.\tCOMMON=1\n"
)


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


def _resolve_pinned_tool(tool: str) -> Path | None:
    from tests.prepared_data import cacheable_tool

    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _is_bgzf_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            fixed = stream.read(12)
            if len(fixed) < 12 or fixed[:4] != b"\x1f\x8b\x08\x04":
                return False
            xlen = struct.unpack("<H", fixed[10:12])[0]
            extra = stream.read(xlen)
            if len(extra) < xlen:
                return False
    except OSError:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si1, si2, slen = (
            extra[pos],
            extra[pos + 1],
            struct.unpack("<H", extra[pos + 2 : pos + 4])[0],
        )
        pos += 4
        if pos + slen > len(extra):
            return False
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            return True
        pos += slen
    return False


@pytest.fixture
def _fast_dbsnp_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests._vcf_cli_helpers import install_cached_build_parser
    from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
    from tests.session_probe_cache import install_session_probe_cache
    from wgsextract_cli.core import process_registry

    install_cached_build_parser(monkeypatch)
    tabix_expected = _resolve_pinned_tool("tabix")
    trusted: list[Any] = []
    if _get_pysam() is not None and tabix_expected is not None:
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[Any],
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) == 3
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if (
                    isinstance(env, Mapping)
                    and isinstance(env.get("PATH"), str)
                    and _matches_tool(command[0], tabix_expected, env["PATH"])
                ):
                    str_args: list[str] = []
                    for part in command[1:]:
                        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
                        if not isinstance(raw, str):
                            str_args = []
                            break
                        str_args.append(raw)
                    out_text: str | None = None
                    pysam = _get_pysam()
                    if pysam is not None and len(str_args) == 2:
                        if str_args[0] == "-l":
                            target = str_args[1]
                            target_path = Path(target)
                            if (
                                target
                                and not target.startswith("-")
                                and target_path.is_file()
                                and Path(f"{target}.tbi").is_file()
                                and _is_bgzf_file(target_path)
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam.set_verbosity(0)
                                    try:
                                        with pysam.TabixFile(target) as tf:
                                            out_text = "".join(
                                                f"{c}\n" for c in tf.contigs
                                            )
                                    except (OSError, ValueError, pysam.SamtoolsError):
                                        out_text = None
                                    finally:
                                        pysam.set_verbosity(prev)
                        elif (
                            not str_args[0].startswith("-")
                            and not str_args[1].startswith("-")
                            and "," not in str_args[1]
                        ):
                            target, region = str_args
                            target_path = Path(target)
                            if (
                                target
                                and region
                                and target_path.is_file()
                                and Path(f"{target}.tbi").is_file()
                                and _is_bgzf_file(target_path)
                            ):
                                with _PYSAM_LOCK:
                                    prev = pysam.set_verbosity(0)
                                    try:
                                        with pysam.TabixFile(target) as tf:
                                            out_text = "".join(
                                                f"{row}\n" for row in tf.fetch(region)
                                            )
                                    except (
                                        OSError,
                                        ValueError,
                                        KeyError,
                                        pysam.SamtoolsError,
                                    ):
                                        out_text = None
                                    finally:
                                        pysam.set_verbosity(prev)
                    if out_text is not None:
                        is_text = bool(
                            kwargs.get("text")
                            or kwargs.get("universal_newlines")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_stream, stdout_data = _deliver_stream(
                            kwargs.get("stdout"),
                            out_text,
                            text=is_text,
                            fallback_stream=sys.stdout,
                        )
                        stderr_stream, stderr_data = _deliver_stream(
                            kwargs.get("stderr"),
                            "",
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _CompletedProcess(
                            [str(part) for part in command],
                            0,
                            stdout=stdout_stream,
                            stderr=stderr_stream,
                            stdout_data=stdout_data,
                            stderr_data=stderr_data,
                        )
            return prev_spawn(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


@pytest.fixture(scope="module")
def _dbsnp_bgzf_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[bytes, bytes]:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, "dbsnp-sample-vcf")
    cache_dir.mkdir(parents=True, exist_ok=True)
    gz = cache_dir / "common_all.vcf.gz"
    tbi = cache_dir / "common_all.vcf.gz.tbi"
    ready = cache_dir / ".ready"
    if not ready.is_file() or not gz.is_file() or not tbi.is_file():
        with build_lock(str(cache_dir / "build.lock")):
            if not ready.is_file() or not gz.is_file() or not tbi.is_file():
                stage = cache_dir / f".stage.{os.getpid()}.{threading.get_ident()}"
                stage.mkdir(parents=True, exist_ok=True)
                try:
                    raw = stage / "common_all.vcf"
                    raw.write_bytes(_SAMPLE_VCF.encode("utf-8"))
                    stage_gz = stage / "common_all.vcf.gz"
                    pysam = _get_pysam()
                    if pysam is not None:
                        with _PYSAM_LOCK:
                            prev = pysam.set_verbosity(0)
                            try:
                                pysam.tabix_compress(
                                    str(raw), str(stage_gz), force=True
                                )
                                pysam.tabix_index(
                                    str(stage_gz), preset="vcf", force=True
                                )
                            finally:
                                pysam.set_verbosity(prev)
                    else:
                        bgzip = get_tool_path("bgzip") or "bgzip"
                        tabix = get_tool_path("tabix") or "tabix"
                        with stage_gz.open("wb") as out_fh:
                            run_command([bgzip, "-c", str(raw)], stdout=out_fh)
                        run_command([tabix, "-f", "-p", "vcf", str(stage_gz)])
                    stage_tbi = Path(f"{stage_gz}.tbi")
                    os.replace(stage_gz, gz)
                    os.replace(stage_tbi, tbi)
                    tmp_ready = stage / ".ready"
                    tmp_ready.write_bytes(b"ok\n")
                    os.replace(tmp_ready, ready)
                finally:
                    shutil.rmtree(stage, ignore_errors=True)
    return gz.read_bytes(), tbi.read_bytes()


@needs_htslib
@pytest.mark.usefixtures("_fast_dbsnp_runtime")
def test_dbsnp_install_lookup_status_and_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _dbsnp_bgzf_fixture: tuple[bytes, bytes],
) -> None:
    from wgsextract_cli.api.data import DataGetParams
    from wgsextract_cli.api.ref import RefStatusParams
    from wgsextract_cli.commands.ref.library_status import ref_status_values

    vcf_bytes, tbi_bytes = _dbsnp_bgzf_fixture
    md5 = hashlib.md5(vcf_bytes, usedforsecurity=False).hexdigest()
    reflib = tmp_path / "reference"

    with serving(data=None) as server:
        server.files["common_all_hg38.vcf.gz"] = vcf_bytes
        server.files["common_all_hg38.vcf.gz.tbi"] = tbi_bytes
        monkeypatch.setitem(
            dbsnp.DBSNP_SOURCES,
            "hg38",
            (server.url_for("common_all_hg38.vcf.gz"), md5),
        )

        result = api.data.get(DataGetParams(dataset="dbsnp", ref=reflib, build="hg38"))
        vcf_path = reflib / "downloads" / "dbsnp_common_hg38.vcf.gz"
        tbi_path = reflib / "downloads" / "dbsnp_common_hg38.vcf.gz.tbi"
        sqlite_path = reflib / "downloads" / "dbsnp_common_hg38.rsid.sqlite"
        assert vcf_path.is_file()
        assert tbi_path.is_file()
        assert sqlite_path.is_file()
        assert {o.path for o in result.outputs} >= {
            str(vcf_path),
            str(tbi_path),
            str(sqlite_path),
        }

        # Offline rsID lookup
        assert dbsnp.validate_rsid_sqlite(sqlite_path, "hg38")
        assert not dbsnp.validate_rsid_sqlite(sqlite_path, "hg19")
        assert dbsnp.lookup_rsid(sqlite_path, "rs429358") == ("19", 44908684)
        assert dbsnp.lookup_rsid(sqlite_path, "RS367896724") == ("1", 10177)
        assert dbsnp.lookup_rsid(sqlite_path, "rs999999999") == ("1", 13116)
        assert dbsnp.lookup_rsid(sqlite_path, "rs123456") == ("X", 154032200)
        assert dbsnp.lookup_rsid(sqlite_path, "rs404") is None
        assert dbsnp.lookup_rsid(sqlite_path, "BRCA1") is None

        # Status values reflect installation
        status = api.ref.status(RefStatusParams(ref=reflib)).details
        values = ref_status_values(status)
        assert values["library.dbsnpInstalled"] == "true"
        assert values["library.dbsnpHg38Installed"] == "true"
        assert values["library.dbsnpHg19Installed"] == "false"

        # Re-run when already complete touches zero network
        server.requests.clear()
        api.data.get(DataGetParams(dataset="dbsnp", ref=reflib, build="hg38"))
        assert server.requests == []

        # Deleting only SQLite index rebuilds it locally without re-downloading VCF
        sqlite_path.unlink()
        assert (
            ref_status_values(api.ref.status(RefStatusParams(ref=reflib)).details)[
                "library.dbsnpInstalled"
            ]
            == "false"
        )
        api.data.get(DataGetParams(dataset="dbsnp", ref=reflib, build="hg38"))
        assert server.requests == []
        assert sqlite_path.is_file()
        assert dbsnp.lookup_rsid(sqlite_path, "rs429358") == ("19", 44908684)

        # CLI delete removes VCF, index, and SQLite DB
        run_wgsextract(
            "data", "remove", "dbsnp", "--build", "hg38", "--ref", str(reflib)
        )
        assert not vcf_path.exists()
        assert not tbi_path.exists()
        assert not sqlite_path.exists()
        after = ref_status_values(api.ref.status(RefStatusParams(ref=reflib)).details)
        assert after["library.dbsnpInstalled"] == "false"
        assert after["library.dbsnpHg38Installed"] == "false"


@needs_htslib
@pytest.mark.usefixtures("_fast_dbsnp_runtime")
def test_dbsnp_md5_mismatch_rejects_corrupt_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _dbsnp_bgzf_fixture: tuple[bytes, bytes],
) -> None:
    from wgsextract_cli.api.data import DataGetParams

    vcf_bytes, tbi_bytes = _dbsnp_bgzf_fixture
    reflib = tmp_path / "reference"

    with serving(data=None) as server:
        server.files["bad.vcf.gz"] = vcf_bytes
        server.files["bad.vcf.gz.tbi"] = tbi_bytes
        monkeypatch.setitem(
            dbsnp.DBSNP_SOURCES,
            "hg38",
            (server.url_for("bad.vcf.gz"), "0" * 32),
        )
        with pytest.raises(api.CommandFailed, match="MD5 mismatch"):
            api.data.get(DataGetParams(dataset="dbsnp", ref=reflib, build="hg38"))
        assert not (reflib / "downloads" / "dbsnp_common_hg38.vcf.gz").exists()
        assert not (reflib / "downloads" / "dbsnp_common_hg38.rsid.sqlite").exists()


def test_dbsnp_delete_refuses_active_installer_lock(tmp_path: Path) -> None:
    from wgsextract_cli.core.file_lock import build_lock
    from wgsextract_cli.core.utils import WGSExtractError

    reflib = tmp_path / "reference"
    downloads = reflib / "downloads"
    downloads.mkdir(parents=True)
    vcf = downloads / "dbsnp_common_hg38.vcf.gz"
    vcf.write_bytes(b"placeholder")
    sqlite_db = downloads / "dbsnp_common_hg38.rsid.sqlite"
    sqlite_db.write_bytes(b"placeholder")

    with build_lock(f"{vcf}.lock"):
        with pytest.raises(WGSExtractError, match="Another run is installing"):
            run_wgsextract(
                "data", "remove", "dbsnp", "--build", "hg38", "--ref", str(reflib)
            )
        assert vcf.exists()
        assert sqlite_db.exists()

    run_wgsextract("data", "remove", "dbsnp", "--build", "hg38", "--ref", str(reflib))
    assert not vcf.exists()
    assert not sqlite_db.exists()


def test_2606_vcf_reference_honors_patched_dbsnp_find_dbsnp_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patching wgsextract_cli.core.dbsnp.find_dbsnp_sqlite still intercepts vcf_reference."""
    from wgsextract_cli.core import dbsnp, vcf_reference

    seen: list[tuple[str | Path, str]] = []

    def fake_find(reflib: str | Path, build: str) -> Path | None:
        seen.append((reflib, build))
        return None

    monkeypatch.setattr(dbsnp, "find_dbsnp_sqlite", fake_find)
    site = vcf_reference.SampledVcfSite(chrom="1", pos=100, rsid="rs123", ref="A")
    result = vcf_reference._match_rsids([site], str(tmp_path))
    assert result is None
    assert seen == [(str(tmp_path), "hg38"), (str(tmp_path), "hg19")]
