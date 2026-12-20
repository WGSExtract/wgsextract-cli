"""Issue #360: Y haplogroup trees from the registry, config.toml and --tree-file,
run end to end with real bcftools on a synthetic VCF."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.http_server import serving
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.yleaf_helpers import MARKERS
from tests.yleaf_helpers import native_tables as native_tables
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.ydna.yleaf_native import custom_trees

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


pytestmark = [
    needs_htslib,
    pytest.mark.usefixtures("native_tables", "reuse_tool_versions"),
]

ROOT = 'ROOT (Y-Chromosome "Adam")'
TREE = {ROOT: ["X"], "X": ["X1", "X2"], "X1": ["X1a"], "X1a": [], "X2": []}
X_MARKERS = (
    "Y\tM-X\tX\t100\tA>G\tA\tG\n"
    "Y\tM-X1\tX1\t110\tA>G\tA\tG\n"
    "Y\tM-X1a\tX1a\t120\tA>G\tA\tG\n"
    "Y\tM-X2\tX2\t150\tA>G\tA\tG\n"
)
# Derived on the synthetic trees' R > R1 > R1b > R1b1 and X > X1 > X1a markers.
GENOTYPES = ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0))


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


class _ManagedCompletedProcess(_CompletedProcess):
    def __enter__(self) -> _ManagedCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> bool:
        for stream in (self.stdout, self.stderr):
            if stream is not None and hasattr(stream, "close"):
                stream.close()
        return False


def _run_y_tree_bcftools_query(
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


def _install_fast_y_tree_queries(monkeypatch: pytest.MonkeyPatch) -> Any | None:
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
                handled = _run_y_tree_bcftools_query(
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
def _fast_y_tree_registry_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_y_tree_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


def _cached_kit_dir(
    tmp_path_factory: pytest.TempPathFactory,
    vcf_bytes: bytes,
) -> Path | None:
    tool_stamps: list[str] = []
    for name in ("bgzip", "tabix"):
        resolved = _resolve_tool(name)
        if resolved is None:
            return None
        tool_stamps.append(f"{name}={resolved}:{file_stamp(resolved)}")
    key_material = "\n".join(
        [hashlib.sha256(vcf_bytes).hexdigest(), *tool_stamps]
    ).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "y-tree-registry-kit")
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
            plain.write_bytes(vcf_bytes)
            bgzip_index(plain)
            ready.touch()
        except BaseException:
            with suppress(FileNotFoundError):
                shutil.rmtree(entry)
            raise
    return entry


@pytest.fixture
def kit(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> str:
    return _kit_at_depth(tmp_path, 20, tmp_path_factory)


def _kit_at_depth(
    tmp_path: Path,
    depth: int,
    tmp_path_factory: pytest.TempPathFactory | None = None,
) -> str:
    vcf_bytes = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "##contig=<ID=chrY,length=57227415>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tkit\n"
        + "".join(
            f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t{gt}:{depth}\n"
            for pos, gt in GENOTYPES
        )
    ).encode("utf-8")
    cached = (
        _cached_kit_dir(tmp_path_factory, vcf_bytes)
        if tmp_path_factory is not None
        else None
    )
    if cached is not None:
        dst = tmp_path / "kit.vcf.gz"
        shutil.copy2(cached / "kit.vcf.gz", dst)
        shutil.copy2(cached / "kit.vcf.gz.tbi", tmp_path / "kit.vcf.gz.tbi")
        return str(dst)
    plain = tmp_path / "kit.vcf"
    plain.write_bytes(vcf_bytes)
    return bgzip_index(plain)


def _configure(text: str) -> None:
    # [y_trees] tables must follow the config's top-level settings.
    config = get_config_path()
    config.write_text(config.read_text(encoding="utf-8") + text, encoding="utf-8")
    reload_settings()


def _toml(path: Path) -> str:
    return json.dumps(path.as_posix())


def _call(kit: str, outdir: Path, *argv: str) -> tuple[list[str], dict]:
    run_wgsextract(
        "lineage", "y", "--input", kit, "--outdir", str(outdir),
        "--no-ref-inference", *argv,
    )  # fmt: skip
    rows = (outdir / "yleaf/hg_prediction.hg").read_text(encoding="utf-8").splitlines()
    return rows, json.loads((outdir / "yleaf/run.json").read_text(encoding="utf-8"))


def _x_tree(folder: Path) -> tuple[Path, Path]:
    folder.mkdir(exist_ok=True)
    (folder / "x.json").write_text(json.dumps(TREE), encoding="utf-8")
    (folder / "x_hg38.txt").write_text(X_MARKERS, encoding="utf-8")
    return folder / "x.json", folder / "x_hg38.txt"


def test_config_tree_is_the_default_and_names_itself(kit, tmp_path, capsys):
    _x_tree(get_config_path().parent / "trees")
    _configure(
        'y_tree = "xtree"\n\n[y_trees.xtree]\nname = "X Tree"\nversion = "2026.1"\n'
        'license = "CC0-1.0"\ntree = "trees/x.json"\n'
        'positions.hg38 = "trees/x_hg38.txt"\n'
    )
    rows, run = _call(kit, tmp_path / "out")
    assert rows[1].split("\t")[1:3] == ["X1a", "M-X1a"]
    assert "tree X Tree 2026.1 (CC0-1.0)" in capsys.readouterr().out
    assert run["tree"]["id"] == "xtree"
    assert run["marker_panel"]["source"] == "custom-tree"
    assert run["marker_panel"]["identifier"] == "x_hg38.txt"


def test_config_copy_of_a_builtin_tree_calls_like_the_builtin(
    kit, tmp_path, native_tables
):
    # The registry must not change a built-in's call; a user copy of its files
    # with the same QC rules is the same tree.
    builtin, _ = _call(kit, tmp_path / "builtin", "--tree", "yfull")
    _configure(
        f'[y_trees.copy]\nversion = "1"\ntree = {_toml(native_tables / "tree.json")}\n'
        f"positions.hg38 = {_toml(native_tables / 'hg38/new_positions.txt')}\n"
        'qc = "yfull"\n'
    )
    copy, _ = _call(kit, tmp_path / "copy", "--tree", "copy")
    assert builtin[1].split("\t")[1] == "R1b1"
    assert copy == builtin


def test_tree_file_with_its_markers(kit, tmp_path, capsys):
    tree, markers = _x_tree(tmp_path / "files")
    rows, run = _call(
        kit, tmp_path / "out", "--tree-file", str(tree), "--pos-file", str(markers)
    )
    assert rows[1].split("\t")[1] == "X1a"
    assert run["tree"]["source"] == str(tree)
    assert "tree x.json" in capsys.readouterr().out
    with pytest.raises(WGSExtractError, match="--tree-file needs --pos-file"):
        _call(kit, tmp_path / "again", "--tree-file", str(tree))
    with pytest.raises(SystemExit):
        _call(kit, tmp_path / "both", "--tree-file", str(tree), "--tree", "isogg")


def test_unknown_tree_lists_the_choices(kit, tmp_path):
    with pytest.raises(WGSExtractError, match="Unknown Y tree 'mine'.*isogg"):
        _call(kit, tmp_path / "out", "--tree", "mine")


def test_config_entry_cannot_shadow_a_builtin_tree(kit, tmp_path):
    _x_tree(get_config_path().parent / "trees")
    _configure(
        '[y_trees.yfull]\nversion = "15"\ntree = "trees/x.json"\n'
        'positions.hg38 = "trees/x_hg38.txt"\n'
    )
    with pytest.raises(WGSExtractError, match="'yfull' is a built-in tree"):
        _call(kit, tmp_path / "out", "--tree", "yfull")


def test_only_the_selected_marker_panel_is_needed(kit, tmp_path):
    # An unreachable ancient panel must not break a normal run, and --ancient
    # must not silently fall back to the normal panel.
    _x_tree(get_config_path().parent / "trees")
    _configure(
        '[y_trees.xtree]\nversion = "1"\ntree = "trees/x.json"\n'
        'positions.hg38 = "trees/x_hg38.txt"\n'
        'positions_ancient.hg19 = {url = "http://127.0.0.1:9/a.txt", '
        f'sha256 = "{"0" * 64}"}}\n'
    )
    rows, run = _call(kit, tmp_path / "normal", "--tree", "xtree")
    assert rows[1].split("\t")[1] == "X1a"
    with pytest.raises(WGSExtractError, match="no hg38 marker table"):
        _call(kit, tmp_path / "ancient", "--tree", "xtree", "--ancient")


@pytest.mark.parametrize("panel", ["remote", "same_path", "pinned_revision"])
def test_1729_custom_tree_hint_needs_no_ancient_panel_download(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, panel: str
):
    kit = _kit_at_depth(tmp_path, 2, tmp_path_factory)
    _, markers = _x_tree(get_config_path().parent / "trees")
    url = 'url = "https://example.invalid/x_hg38.txt"'
    digest = hashlib.sha256(markers.read_bytes()).hexdigest()
    regular = '"trees/x_hg38.txt"'
    if panel == "pinned_revision":
        library = tmp_path / "references"
        _configure(f"reference_library = {_toml(library)}\n")
        cached = library / "yleaf/trees/custom" / digest / markers.name
        cached.parent.mkdir(parents=True)
        cached.write_bytes(markers.read_bytes())
        regular = f'{{{url}, sha256 = "{digest}"}}'
    distinct_panel = panel != "same_path"
    location = url if distinct_panel else 'path = "trees/x_hg38.txt"'
    ancient_digest = "0" * 64 if distinct_panel else digest
    _configure(
        '[y_trees.xtree]\nversion = "1"\ntree = "trees/x.json"\n'
        f"positions.hg38 = {regular}\n"
        f'positions_ancient.hg38 = {{{location}, sha256 = "{ancient_digest}"}}\n'
    )
    result = CommandResult(command="lineage y")
    with collecting(result):
        rows, _ = _call(kit, tmp_path / "out", "--tree", "xtree", "--min-reads", "2")
    assert rows[1].split("\t")[1] == "X1a"
    assert (
        "y_low_pass" in {warning.code for warning in result.warnings}
    ) is distinct_panel


def test_missing_tree_file_is_a_file_not_found_error(kit, tmp_path):
    _, markers = _x_tree(tmp_path / "files")
    with pytest.raises(WGSExtractError, match="--tree-file file not found"):
        _call(
            kit, tmp_path / "out", "--tree-file", str(tmp_path / "none.json"),
            "--pos-file", str(markers),
        )  # fmt: skip


@pytest.mark.parametrize(
    ("entry", "tree", "markers", "message"),
    [
        ('positons.hg38 = "m.txt"', TREE, X_MARKERS, "Did you mean 'positions'"),
        ('positions.hg19 = "m.txt"', TREE, X_MARKERS, "no hg38 marker table"),
        (
            'positions.hg38 = {url = "https://example.org/m.txt"}',
            TREE,
            X_MARKERS,
            "a url needs its sha256",
        ),
        ('positions.hg38 = "m.txt"', {"X": []}, X_MARKERS, "starting at"),
        (
            'positions.hg38 = "m.txt"',
            {k: v for k, v in TREE.items() if k != "X2"},
            X_MARKERS,
            r'"X2", a child of "X", has no entry .* "X2": \[\]',
        ),
        (
            'positions.hg38 = "m.txt"',
            {**TREE, "X2": ["X1a"]},
            X_MARKERS,
            'node "X1a" is a child of both',
        ),
        (
            'positions.hg38 = "m.txt"',
            TREE,
            "Y\tM-X\tX\t100\tA>G\tA\n",
            r"m.txt:1: expected 7 tab-separated columns",
        ),
        (
            'positions.hg38 = "m.txt"',
            TREE,
            X_MARKERS + "Y\tM-Z\tZ9\t160\tA>G\tA\tG\n",
            r"1 of 5 markers .* line 5: 'Z9'",
        ),
        (
            'positions.hg38 = "m.txt"',
            TREE,
            "chr1\tM-X\tX\t100\tA>G\tA\tG\n",
            r"m.txt:1: chromosome 'chr1' is not chrY",
        ),
        (
            'positions.hg38 = "m.txt"\nqc = "yfull"',
            TREE,
            X_MARKERS,
            "Use qc = 'none'",
        ),
    ],
)
def test_bad_custom_trees_say_what_to_fix(kit, tmp_path, entry, tree, markers, message):
    folder = get_config_path().parent
    (folder / "t.json").write_text(json.dumps(tree), encoding="utf-8")
    (folder / "m.txt").write_text(markers, encoding="utf-8")
    _configure(f'[y_trees.bad]\nversion = "1"\ntree = "t.json"\n{entry}\n')
    with pytest.raises(WGSExtractError, match=message):
        _call(kit, tmp_path / "out", "--tree", "bad")
    assert not (tmp_path / "out/yleaf/hg_prediction.hg").exists()


def test_remote_tree_files_are_pinned_and_cached(kit, tmp_path, monkeypatch):
    monkeypatch.setattr(
        downloads, "resolve_github_release_asset_sha256", lambda u: None
    )
    monkeypatch.setattr(downloads.time, "sleep", lambda s: None)
    tree = json.dumps(TREE).encode()
    files = {"x.json": tree, "x_hg38.txt": X_MARKERS.encode()}
    library = tmp_path / "reflib"
    with serving(None, files) as server:
        sha = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
        signed = server.url_for("x.json") + "?token=SECRET"
        _configure(
            f"reference_library = {_toml(library)}\n\n[y_trees.remote]\n"
            f'version = "1"\ntree = {{url = "{signed}", sha256 = "{sha["x.json"]}"}}\n'
            "positions.hg38 = {url = "
            f'"{server.url_for("x_hg38.txt")}", sha256 = "{sha["x_hg38.txt"]}"}}\n'
        )
        rows, run = _call(kit, tmp_path / "first", "--tree", "remote", "--download")
        assert rows[1].split("\t")[1] == "X1a"
        # A signed URL's token stays out of the run's provenance.
        assert run["tree"]["source"] == server.url_for("x.json")
        cached = library / "yleaf/trees/custom" / sha["x.json"] / "x.json"
        assert cached.read_bytes() == tree
        fetched = len(server.gets())
        _call(kit, tmp_path / "second", "--tree", "remote")
        assert len(server.gets()) == fetched

        # A changed upstream file is refused, not silently used.
        server.files["x_hg38.txt"] = MARKERS.encode()
        _configure(
            '\n[y_trees.changed]\nversion = "1"\n'
            f"tree = {_toml(cached)}\npositions.hg38 = {{url = "
            f'"{server.url_for("x_hg38.txt")}", sha256 = "{"0" * 64}"}}\n'
        )
        with pytest.raises(
            WGSExtractError, match="Check the URL and the pinned sha256"
        ):
            _call(kit, tmp_path / "third", "--tree", "changed", "--download")


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://h/trees/x_hg38.txt?sig=1", True),
        ("https://h/C:evil.json", False),
        ("https://h/x.json:stream", False),
        ("https://h/a/%2E%2E", False),
        ("https://h/a/..%5Cevil.json", False),
        ("https://h/", False),
    ],
)
def test_remote_file_cache_names_stay_in_their_folder_on_windows(url, kept):
    # Issue #360 review: "C:evil.json" or "x.json:s" escaped the cache folder
    # or named an NTFS alternate data stream.
    folder = r"C:\reflib\yleaf\trees\custom\abc"
    name = custom_trees.cache_name(url, "f" * 64)
    path = ntpath.join(folder, name)
    assert ntpath.dirname(path) == folder
    assert ":" not in ntpath.splitdrive(path)[1]
    assert (name == url.split("/")[-1].split("?")[0]) is kept
