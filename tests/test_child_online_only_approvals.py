"""Server and pipeline approvals at real CLI subprocess boundaries (#2581)."""

import hashlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.online_only_helpers import _offline
from wgsextract_cli.api import use_config
from wgsextract_cli.api.vcf_specs.annotations import AnnotateChainParams
from wgsextract_cli.commands.annotate.chain import run_chain_annotate
from wgsextract_cli.commands.dev.benchmark.execution import _run_cli_step
from wgsextract_cli.commands.workflow._types import AnalyzeJob
from wgsextract_cli.commands.workflow._workflows import run_cli_subcommand
from wgsextract_cli.core import execution_context
from wgsextract_cli.core.benchmark_models import BenchmarkJob
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.server.job_paths import online_only_input_paths
from wgsextract_cli.server.online_only_approval import (
    online_only_digest,
    require_online_only_approval,
)

pytestmark = needs_htslib

_SITECUSTOMIZE_TEMPLATE = """\
import sys

if sys.orig_argv[1:3] == ["-m", "wgsextract_cli.main"]:
    import builtins
    import io
    import os
    import zipfile
    from pathlib import Path
    from types import SimpleNamespace
    from wgsextract_cli.core import paths as core_paths

    _target = Path({target!r})
    _approved = {approved!r}
    _real_os_stat = os.stat
    _real_path_stat = Path.stat
    _real_path_lstat = Path.lstat
    _real_scandir = os.scandir

    def _stat_key(info):
        return (
            info.st_dev,
            info.st_ino,
            info.st_mtime_ns,
            info.st_size,
            info.st_ctime_ns,
        )

    _offline_key = _stat_key(_target.stat())
    _offline_attrs = (
        core_paths.FILE_ATTRIBUTE_OFFLINE
        | core_paths.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
    )
    _cloud_tag = 0x9000001A

    def _decorate(result, key=None):
        if (_stat_key(result) if key is None else key) != _offline_key:
            return result
        return SimpleNamespace(
            st_mode=result.st_mode,
            st_ino=result.st_ino,
            st_dev=result.st_dev,
            st_nlink=result.st_nlink,
            st_uid=result.st_uid,
            st_gid=result.st_gid,
            st_size=result.st_size,
            st_atime=result.st_atime,
            st_mtime=result.st_mtime,
            st_ctime=result.st_ctime,
            st_atime_ns=result.st_atime_ns,
            st_mtime_ns=result.st_mtime_ns,
            st_ctime_ns=result.st_ctime_ns,
            st_file_attributes=_offline_attrs,
            st_reparse_tag=_cloud_tag,
        )

    class _DecoratedEntry:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def stat(self, *, follow_symlinks=True):
            result = self._inner.stat(follow_symlinks=follow_symlinks)
            info = result
            if sys.platform == "win32" and not result.st_ino:
                info = _real_os_stat(
                    self._inner.path, follow_symlinks=follow_symlinks
                )
            return _decorate(result, key=_stat_key(info))

    class _DecoratedScandir:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self._inner.__exit__(*exc_info)

        def __iter__(self):
            return self

        def __next__(self):
            return _DecoratedEntry(next(self._inner))

        def close(self):
            self._inner.close()

    def _fake_os_stat(path, *args, **kwargs):
        return _decorate(_real_os_stat(path, *args, **kwargs))

    def _fake_path_stat(self, *args, **kwargs):
        return _decorate(_real_path_stat(self, *args, **kwargs))

    def _fake_path_lstat(self):
        return _decorate(_real_path_lstat(self))

    def _wrapped_scandir(path="."):
        return _DecoratedScandir(_real_scandir(path))

    core_paths.sys = SimpleNamespace(platform="win32")
    os.stat = _fake_os_stat
    Path.stat = _fake_path_stat
    Path.lstat = _fake_path_lstat
    os.scandir = _wrapped_scandir
    os.supports_fd = os.supports_fd | {{_wrapped_scandir}}

    if not _approved:
        _resolved = _target.resolve()
        _real_open = builtins.open
        _real_os_open = os.open
        _real_read_bytes = Path.read_bytes
        _real_zip = zipfile.ZipFile

        def _is_forbidden(candidate):
            if isinstance(candidate, (str, os.PathLike)):
                try:
                    return Path(candidate).resolve() == _resolved
                except OSError:
                    return False
            return False

        def _guarded_open(file, *args, **kwargs):
            if _is_forbidden(file):
                raise AssertionError(
                    f"Unexpected open() on online-only file: {{file}}"
                )
            return _real_open(file, *args, **kwargs)

        def _guarded_os_open(path, flags, *args, **kwargs):
            dir_fd = kwargs.get("dir_fd")
            if dir_fd is None and _is_forbidden(path):
                raise AssertionError(
                    f"Unexpected os.open() on online-only file: {{path}}"
                )
            if (
                dir_fd is not None
                and isinstance(path, str)
                and path == _target.name
                and not (flags & getattr(os, "O_DIRECTORY", 0))
            ):
                raise AssertionError(
                    f"Unexpected dir_fd os.open() on online-only file: {{path}}"
                )
            return _real_os_open(path, flags, *args, **kwargs)

        def _guarded_read_bytes(self):
            if _is_forbidden(self):
                raise AssertionError(
                    f"Unexpected read_bytes() on online-only file: {{self}}"
                )
            return _real_read_bytes(self)

        def _guarded_zip(file, *args, **kwargs):
            if _is_forbidden(file):
                raise AssertionError(
                    f"Unexpected ZipFile() on online-only file: {{file}}"
                )
            return _real_zip(file, *args, **kwargs)

        builtins.open = _guarded_open
        io.open = _guarded_open
        os.open = _guarded_os_open
        os.supports_dir_fd = os.supports_dir_fd | {{_guarded_os_open}}
        Path.read_bytes = _guarded_read_bytes
        zipfile.ZipFile = _guarded_zip
"""


def _query_vcf(vcf: str | Path, fmt: str) -> list[str]:
    from tests.vcf_annotation_helpers import _query

    return _query(vcf, fmt)


@pytest.fixture
def child_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Path, bool], None]:
    """Simulate the same placeholder in the parent and in its fresh CLI children."""
    startup = tmp_path / "startup"
    startup.mkdir()
    root = Path(__file__).resolve().parents[1]
    search = [str(startup), str(root)]
    if existing := os.environ.get("PYTHONPATH"):
        search.append(existing)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(search))

    def mark(path: Path, approved: bool) -> None:
        _offline(monkeypatch, path)
        code = _SITECUSTOMIZE_TEMPLATE.format(target=str(path), approved=approved)
        (startup / "sitecustomize.py").write_bytes(code.encode("utf-8"))

    return mark


def _server_approvals(*files: Path) -> frozenset[str]:
    return require_online_only_approval(
        files, allow_online_only=True, digest=online_only_digest(files)
    )


@pytest.fixture(scope="module")
def _cadd_inputs_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.vcf_annotation_helpers import _sample, _tsv
    from tests.vep_pgs_helpers import shared_basetemp_cache

    checkout_key = hashlib.sha256(str(Path(__file__).resolve()).encode()).hexdigest()[
        :12
    ]
    cache_root = shared_basetemp_cache(
        tmp_path_factory, f"child-online-only-cadd-v2-{checkout_key}"
    )
    cache_root.mkdir(parents=True, exist_ok=True)
    ready = cache_root / ".ready"
    data_dir = cache_root / "data"
    if not ready.is_file():
        with build_lock(str(cache_root / ".build.lock")):
            if not ready.is_file():
                if data_dir.exists():
                    shutil.rmtree(data_dir)
                (data_dir / "library").mkdir(parents=True)
                sample = _sample(
                    data_dir,
                    ["100 snv C T . PASS . GT 0/1"],
                    length=500,
                    reference="hg38",
                )
                write_fasta(
                    Path(sample).with_name("hg38.fa"),
                    {"chr1": "A" * 99 + "C" + "A" * 400},
                )
                _tsv(
                    data_dir / "library" / "cadd_hg38.tsv.gz",
                    "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED",
                    ["1 100 C T 2.5 24.1"],
                )
                tmp_ready = cache_root / f".ready.{os.getpid()}.tmp"
                tmp_ready.write_bytes(b"ok\n")
                tmp_ready.replace(ready)
    return data_dir


@pytest.fixture
def cadd_inputs(
    tmp_path: Path, _cadd_inputs_template: Path
) -> tuple[Path, Path, str, Path]:
    library = tmp_path / "library"
    library.mkdir()
    sample_dir = tmp_path / "in"
    sample_dir.mkdir()
    for src in (_cadd_inputs_template / "in").iterdir():
        shutil.copy2(src, sample_dir / src.name)
    for src in (_cadd_inputs_template / "library").iterdir():
        shutil.copy2(src, library / src.name)
    sample = str(sample_dir / "sample.vcf.gz")
    fasta = sample_dir / "hg38.fa"
    snv = library / "cadd_hg38.tsv.gz"
    return library, fasta, sample, snv


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "undisclosed"])
def test_2581_server_chain_cadd_uses_only_admitted_online_only_approvals(
    cadd_inputs: tuple[Path, Path, str, Path],
    child_placeholder: Callable[[Path, bool], None],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    approved: bool,
) -> None:
    library, fasta, sample, snv = cadd_inputs
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f'reference_library = "{library.as_posix()}"\n',
        encoding="utf-8",
    )
    use_config(config)
    indel = fasta.with_name("cadd_indel_hg38.tsv.gz")
    if not approved:
        from tests.vcf_annotation_helpers import _tsv

        _tsv(indel, "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED", ["1 400 AA A 4.2 31"])
        # The parent selects the FASTA but not the track beside it. Passing the
        # resolved FASTA as --ref lets standalone CADD discover that track.
        resolved = ReferenceLibrary(library, input_path=sample)
        assert resolved.fasta == str(fasta)
        assert resolved.cadd_indel_file is None
        assert ReferenceLibrary(fasta, input_path=sample).cadd_indel_file == str(indel)
    child_placeholder(snv if approved else indel, approved)
    outdir = tmp_path / "out"
    params = AnnotateChainParams(
        input=Path(sample), outdir=outdir, ref=library, annotations="cadd"
    )
    files = online_only_input_paths("annotate/chain", params, params.to_dict(), None)
    assert files == ((snv,) if approved else ())
    final = outdir / "chain_annotated.vcf.gz"
    with execution_context.bound(
        server_job=True, approved_online_only=_server_approvals(*files)
    ):
        if approved:
            run_chain_annotate(params)
            assert _query_vcf(final, "%ID:%CADD_PHRED\n") == ["snv:24.1"]
        else:
            with pytest.raises(WGSExtractError, match="Annotation step 'cadd' failed"):
                run_chain_annotate(params)
            assert indel.name in caplog.text
            assert "--allow-online-only PATH" in caplog.text
            assert not final.exists()


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "refused"])
def test_2581_analyze_child_requires_parent_approval_for_online_only_track(
    cadd_inputs: tuple[Path, Path, str, Path],
    child_placeholder: Callable[[Path, bool], None],
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    approved: bool,
) -> None:
    library, _, sample, snv = cadd_inputs
    child_placeholder(snv, approved)
    outdir = tmp_path / "out"
    final = outdir / "chain_annotated.vcf.gz"
    job = AnalyzeJob(ref=str(library), threads=1)
    command = [
        "annotate",
        "chain",
        "--input",
        sample,
        "--outdir",
        str(outdir),
        "--annotations",
        "cadd",
    ]
    with execution_context.bound(
        server_job=True,
        approved_online_only=_server_approvals(snv) if approved else frozenset(),
    ):
        if approved:
            run_cli_subcommand(command, job)
            assert _query_vcf(final, "%ID:%CADD_PHRED\n") == ["snv:24.1"]
        else:
            with pytest.raises(WGSExtractError, match="Subcommand failed"):
                run_cli_subcommand(command, job)
            error = capfd.readouterr().err
            assert snv.name in error
            assert "--allow-online-only PATH" in error
            assert not final.exists()


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "refused"])
def test_2581_benchmark_child_requires_parent_approval_for_online_only_fasta(
    child_placeholder: Callable[[Path, bool], None], tmp_path: Path, approved: bool
) -> None:
    fasta = tmp_path / "hg38.fa"
    fasta.write_bytes(b">chr1\nAAAA\n")
    child_placeholder(fasta, approved)
    index = fasta.with_suffix(".fa.fai")
    with execution_context.bound(
        cli_run=True,
        approved_online_only=_server_approvals(fasta) if approved else frozenset(),
    ):
        result = _run_cli_step(
            BenchmarkJob(threads=1),
            "Index",
            "index",
            ["ref", "index", "--ref", str(fasta)],
            tmp_path,
            tmp_path / "logs",
            [index],
        )
    assert result.stderr_log is not None
    error = Path(result.stderr_log).read_text(encoding="utf-8")
    if approved:
        assert result.status == "PASS", error
        assert index.read_text(encoding="utf-8").split()[:2] == ["chr1", "4"]
    else:
        assert result.status == "FAIL"
        assert fasta.name in error
        assert "--allow-online-only PATH" in error
        assert not index.exists()
