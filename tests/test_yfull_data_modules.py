"""Issue #503: the yfull tree's CC-BY-4.0 tree and CC-BY-SA YBrowse-derived
marker tables are separate data modules, each pinned and fetched only when a
run needs it. Served from a local HTTP server; real bcftools on a synthetic VCF."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.http_server import RangeServer, serving
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.yleaf_helpers import MARKERS, make_data
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.ydna.yleaf_native import trees

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL: Any = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _load_pysam() -> Any:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        with _PYSAM_LOCK:
            if _PYSAM_MOD is _PYSAM_SENTINEL:
                try:
                    import pysam as mod
                except ImportError:  # pragma: no cover - Windows/minimal fallback
                    mod = None
                _PYSAM_MOD = mod
    return _PYSAM_MOD


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, (str, os.PathLike)):
        return False
    raw_cwd = os.fspath(cwd)
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return False
    candidate = Path(raw_cwd)
    try:
        return candidate.is_dir() and candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

TREE = {
    'ROOT (Y-Chromosome "Adam")': ["R"],
    "R": ["R1"],
    "R1": ["R1b"],
    "R1b": ["R1b1"],
    "R1b1": [],
}
TREE_FILES = {"tree.json": json.dumps(TREE).encode(), "LICENSE-YTree.md": b"CC-BY"}
POSITIONS_FILES = {
    "NOTICE-YBrowse.md": b"CC-BY-SA",
    **{
        f"{build}/new_positions{kind}.txt": MARKERS.encode()
        for build in trees.BUILDS
        for kind in ("", "_ancient")
    },
}
_KIT_VCF_BYTES = (
    "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=57227415>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
    '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tkit\n"
    + "".join(
        f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t1:20\n"
        for pos in (100, 110, 120, 130)
    )
    + "chrY\t135\t.\tC\tT\t50\tPASS\t.\tGT:DP\t1:20\n"
).encode("utf-8")


class _ManagedCompletedProcess(_CompletedProcess):
    def __enter__(self) -> _ManagedCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> bool:
        for stream in (self.stdout, self.stderr):
            if stream is not None and hasattr(stream, "close"):
                stream.close()
        return False


def _resolve_tool(tool: str) -> Path | None:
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


def _run_yfull_modules_bcftools_query(
    cmd: Sequence[Any],
    *,
    pysam_mod: Any,
    bcftools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    if pysam_mod is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    if any(not isinstance(item, (str, os.PathLike)) for item in cmd[1:]):
        return None
    if not _matches_tool(exe, bcftools_expected, path_env):
        return None
    args = [str(item) for item in cmd[1:]]

    # bcftools view [--no-version -h | -h --no-version] <path>
    if (
        len(args) == 4
        and args[0] == "view"
        and set(args[1:3]) == {"-h", "--no-version"}
    ):
        target = args[-1]
        if target == "-" or target.startswith("-"):
            return None
        if "##idx##" in target:
            vcf_path, idx_path = target.split("##idx##", 1)
            if not Path(vcf_path).is_file() or not Path(idx_path).is_file():
                return None
            target = vcf_path
        elif not Path(target).is_file():
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(target) as vf:
                    return (0, str(vf.header), "")
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # bcftools view -r <contig> -i CHROM="Y" || CHROM="chrY" -H <path>
    if (
        len(args) == 7
        and args[0] == "view"
        and args[1] == "-r"
        and args[3] == "-i"
        and args[4] == 'CHROM="Y" || CHROM="chrY"'
        and args[5] == "-H"
    ):
        region, target = args[2], args[6]
        if (
            not region
            or region.startswith("-")
            or ":" in region
            or "," in region
            or target == "-"
            or target.startswith("-")
            or not Path(target).is_file()
            or not (Path(f"{target}.tbi").is_file() or Path(f"{target}.csi").is_file())
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.VariantFile(target) as vf:
                    if len(vf.header.samples) != 1:
                        return None
                    if region not in vf.header.contigs:
                        return (0, "", "")
                    body = "".join(
                        str(rec)
                        for rec in vf.fetch(contig=region)
                        if rec.chrom in {"Y", "chrY"}
                    )
                    return (0, body, "")
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    return None


def _install_fast_yfull_modules_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> Any | None:
    pysam_mod = _load_pysam()
    if pysam_mod is None:
        return None
    bcftools_expected = _resolve_tool("bcftools")
    if bcftools_expected is None:
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: Any,
        key: str,
        command: Any,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory in (None, subprocess.Popen)
            and isinstance(command, Sequence)
            and not isinstance(command, (str, bytes))
            and command
            and isinstance(command[0], str)
        ):
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            if (
                _same_cwd(kwargs.get("cwd"))
                and stdin in (None, subprocess.DEVNULL)
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
            ):
                handled = _run_yfull_modules_bcftools_query(
                    command,
                    pysam_mod=pysam_mod,
                    bcftools_expected=bcftools_expected,
                    path_env=env["PATH"],
                )
                if handled is not None:
                    rc, out_text, err_text = handled
                    text_mode = bool(
                        kwargs.get("text")
                        or kwargs.get("universal_newlines")
                        or kwargs.get("encoding") is not None
                    )
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        out_text,
                        text=text_mode,
                        fallback_stream=sys.stdout,
                    )
                    err_stream, err_data = _deliver_stream(
                        kwargs.get("stderr"),
                        err_text,
                        text=text_mode,
                        fallback_stream=sys.stderr,
                    )
                    return _ManagedCompletedProcess(
                        [str(item) for item in command],
                        rc,
                        stdout=out_stream,
                        stderr=err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_yfull_data_modules_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_yfull_modules_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as stream:
        for name, payload in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(payload)
            stream.addfile(entry, io.BytesIO(payload))
    return buffer.getvalue()


def _pins(files: dict[str, bytes]) -> dict[str, dict]:
    return {
        name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in files.items()
    }


@pytest.fixture
def served(tmp_path, monkeypatch):
    """The yfull modules on a local server; Yleaf's own data stays synthetic."""
    yleaf = make_data(tmp_path / "yleaf-data")
    isogg = yleaf / "hg38/isogg_positions_hg38.txt"
    isogg.write_text(
        MARKERS + "Y\tM-transition\tR1b1\t135\tC>T\tC\tT\n", encoding="utf-8"
    )
    audit = yleaf / "polarity.json"
    audit_data = json.loads(audit.read_text(encoding="utf-8"))
    audit_data["tables"]["isogg/hg38"]["sha256"] = hashlib.sha256(
        isogg.read_bytes()
    ).hexdigest()
    audit.write_text(json.dumps(audit_data), encoding="utf-8")
    archives = {
        "tree": ("yfull-tree-1.0.tar.gz", TREE_FILES),
        "positions": ("yfull-ybrowse-positions-1.0.tar.gz", POSITIONS_FILES),
        "polarity": (
            "y-polarity-1.0.tar.gz",
            {"polarity.json": (yleaf / "polarity.json").read_bytes()},
        ),
    }
    blobs = {name: _archive(files) for name, files in archives.values()}
    monkeypatch.setattr(trees, "ensure_data", lambda *a, **k: yleaf)
    monkeypatch.setattr(downloads.time, "sleep", lambda s: None)
    library = tmp_path / "reflib"
    config = get_config_path()
    config.write_text(
        f"reference_library = {json.dumps(library.as_posix())}\n"
        + config.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    reload_settings()
    with serving(None, blobs) as server:
        modules = {
            module: {
                "folder": name.removesuffix("-1.0.tar.gz"),
                "license": module,
                "notice": f"Downloading the {module} module (licence {module}).",
                "url": server.url_for(name),
                "sha256": hashlib.sha256(blobs[name]).hexdigest(),
                "files": _pins(files),
            }
            for module, (name, files) in archives.items()
        }
        meta = {**trees.MANIFEST["trees"]["yfull"], "version": "1.0"}
        meta.update(
            data="modules",
            modules={key: modules[key] for key in ("tree", "positions")},
        )
        monkeypatch.setitem(trees.MANIFEST["trees"], "yfull", meta)
        for tree in ("ftdna", "isogg"):
            monkeypatch.setitem(
                trees.MANIFEST["trees"],
                tree,
                {
                    **trees.MANIFEST["trees"][tree],
                    "modules": {"polarity": modules["polarity"]},
                },
            )
        server.library = library  # type: ignore[attr-defined]
        yield server


def _cached_kit_dir(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    tool_stamps: list[str] = []
    for name in ("bgzip", "tabix"):
        resolved = _resolve_tool(name)
        if resolved is None:
            return None
        tool_stamps.append(f"{name}={resolved}:{file_stamp(resolved)}")
    key_material = "\n".join(
        [hashlib.sha256(_KIT_VCF_BYTES).hexdigest(), *tool_stamps]
    ).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "yfull-data-modules-kit")
    entry = cache_root / digest
    ready = entry / ".ready"
    if (
        ready.is_file()
        and (entry / "kit.vcf.gz").is_file()
        and (entry / "kit.vcf.gz.tbi").is_file()
    ):
        return entry
    cache_root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if (
            ready.is_file()
            and (entry / "kit.vcf.gz").is_file()
            and (entry / "kit.vcf.gz.tbi").is_file()
        ):
            return entry
        if entry.exists():
            shutil.rmtree(entry)
        entry.mkdir(parents=True)
        try:
            plain = entry / "kit.vcf"
            plain.write_bytes(_KIT_VCF_BYTES)
            bgzip_index(plain)
            ready.touch()
        except BaseException:
            with suppress(FileNotFoundError):
                shutil.rmtree(entry)
            raise
    return entry


@pytest.fixture
def kit(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> str:
    cached = _cached_kit_dir(tmp_path_factory)
    if cached is not None:
        dst = tmp_path / "kit.vcf.gz"
        shutil.copy2(cached / "kit.vcf.gz", dst)
        shutil.copy2(cached / "kit.vcf.gz.tbi", tmp_path / "kit.vcf.gz.tbi")
        return str(dst)
    plain = tmp_path / "kit.vcf"
    plain.write_bytes(_KIT_VCF_BYTES)
    return bgzip_index(plain)


def _call(kit, outdir, *argv) -> str:
    run_wgsextract(
        "lineage", "y", "--input", kit, "--outdir", str(outdir),
        "--no-ref-inference", "--build", "hg38", *argv,
    )  # fmt: skip
    rows = (outdir / "yleaf/hg_prediction.hg").read_text(encoding="utf-8").splitlines()
    return rows[1].split("\t")[1]


def _installed(server) -> set[str]:
    return {
        spec["folder"]
        for module, spec in trees.MANIFEST["trees"]["yfull"]["modules"].items()
        if trees.module_root("yfull", module, server.library).is_dir()
    }


def test_other_trees_never_fetch_either_yfull_module(served, kit, tmp_path):
    # Issue #1168: the new independent polarity module still needs explicit
    # consent. It does not fetch either YFull tree/positions module.
    with pytest.raises(WGSExtractError, match="--download"):
        _call(kit, tmp_path / "offline", "--tree", "isogg")
    assert not served.paths
    assert _call(kit, tmp_path / "out", "--tree", "isogg", "--download") == "R1b1"
    assert set(served.paths) == {"y-polarity-1.0.tar.gz"}
    assert _installed(served) == set()
    served.paths.clear()
    assert _call(kit, tmp_path / "cached", "--tree", "isogg") == "R1b1"
    assert not served.paths


def test_issue1168_polarity_module_is_shared_offline_between_trees(
    served: RangeServer, kit: str, tmp_path: Path
) -> None:
    _call(kit, tmp_path / "first", "--tree", "isogg", "--download")
    assert set(served.paths) == {"y-polarity-1.0.tar.gz"}
    served.paths.clear()
    _call(kit, tmp_path / "second", "--tree", "ftdna")
    assert not served.paths
    first = json.loads((tmp_path / "first/yleaf/run.json").read_text(encoding="utf-8"))
    second = json.loads(
        (tmp_path / "second/yleaf/run.json").read_text(encoding="utf-8")
    )
    assert (
        first["marker_panel"]["polarity"]["sha256"]
        == second["marker_panel"]["polarity"]["sha256"]
    )


def test_isogg_ancient_filters_deamination_after_polarity_correction(
    served: RangeServer, kit: str, tmp_path: Path
) -> None:
    assert _call(kit, tmp_path / "regular", "--tree", "isogg", "--download") == "R1b1"
    assert _call(kit, tmp_path / "ancient", "--tree", "isogg", "--ancient") == "R1b1"
    regular = (tmp_path / "regular/yleaf/kit/kit.out").read_text(encoding="utf-8")
    ancient = (tmp_path / "ancient/yleaf/kit/kit.out").read_text(encoding="utf-8")
    assert "\t135\tM-transition\tR1b1\tC>T\t" in regular
    assert "\t135\tM-transition\tR1b1\tC>T\t" not in ancient
    assert "\t130\tM-leaf\tR1b1\tA>G\t" in ancient


def test_yfull_with_own_markers_fetches_only_the_tree_module(served, kit, tmp_path):
    panel = tmp_path / "panel.txt"
    panel.write_text(MARKERS, encoding="utf-8")
    assert (
        _call(kit, tmp_path / "out", "--download", "--pos-file", str(panel)) == "R1b1"
    )
    assert set(served.paths) == {"yfull-tree-1.0.tar.gz"}
    assert _installed(served) == {"yfull-tree"}


def test_yfull_fetches_both_modules_once_with_a_licence_notice(
    served, kit, tmp_path, caplog
):
    caplog.set_level(logging.INFO)
    assert _call(kit, tmp_path / "first", "--download") == "R1b1"
    assert _installed(served) == {"yfull-tree", "yfull-ybrowse-positions"}
    tree = trees.module_root("yfull", "tree", served.library)
    assert sorted(p.name for p in tree.iterdir()) == sorted(TREE_FILES)
    notices = [r.message for r in caplog.records if "licence" in r.message]
    assert notices == [
        "Downloading the tree module (licence tree).",
        "Downloading the positions module (licence positions).",
    ]
    fetched = len(served.gets())
    caplog.clear()
    assert _call(kit, tmp_path / "second") == "R1b1"
    assert len(served.gets()) == fetched
    assert not [r for r in caplog.records if "licence" in r.message]


def test_each_module_is_verified_against_its_own_pin(served, kit, tmp_path):
    # A tampered positions archive is refused; the tree module is unaffected.
    good = served.files["yfull-ybrowse-positions-1.0.tar.gz"]
    served.files["yfull-ybrowse-positions-1.0.tar.gz"] = _archive(
        {**POSITIONS_FILES, "hg38/new_positions.txt": b"tampered"}
    )
    with pytest.raises(WGSExtractError, match="yfull-ybrowse-positions 1.0"):
        _call(kit, tmp_path / "bad", "--download")
    assert _installed(served) == {"yfull-tree"}
    positions = trees.module_root("yfull", "positions", served.library)
    assert not positions.exists()

    # A corrupted installed table is replaced from its own module only.
    served.files["yfull-ybrowse-positions-1.0.tar.gz"] = good
    assert _call(kit, tmp_path / "ok", "--download") == "R1b1"
    (positions / "hg38/new_positions.txt").write_text("corrupt", encoding="utf-8")
    served.paths.clear()
    assert _call(kit, tmp_path / "repaired", "--download") == "R1b1"
    assert set(served.paths) == {"yfull-ybrowse-positions-1.0.tar.gz"}
    assert (positions / "hg38/new_positions.txt").read_text(encoding="utf-8") == MARKERS
