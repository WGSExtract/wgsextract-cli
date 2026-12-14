import gzip
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import _CompletedProcess, _deliver_stream
from tests.lineage_test_helpers import run_cli_in_process
from tests.microarray_helpers import kit_text
from tests.prepared_data import cacheable_tool
from tests.server_helpers import DAEMON_DIR, Client, _serve
from tests.smoke_utils import verify_vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_tabix_tsv
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands import serve as serve_cmd
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()
_REAL_BUILD_PARSER = cli_parser.build_parser
_LAZY_PARSER_CACHE: dict[tuple[tuple[str, str], ...], tuple[Any, Any]] = {}


def _cached_lazy_parser() -> tuple[Any, Any]:
    key = tuple(
        sorted((k, repr(v)) for k, v in settings.items() if k != "state_directory")
    )
    cached = _LAZY_PARSER_CACHE.get(key)
    if cached is None:
        cached = _REAL_BUILD_PARSER(lazy=True)
        _LAZY_PARSER_CACHE[key] = cached
    return cached


_GO_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "XDG_CACHE_HOME",
    "GOPATH",
    "GOMODCACHE",
    "GOCACHE",
)
_HOST_GO_ENV: dict[str, str | None] = {key: os.environ.get(key) for key in _GO_ENV_KEYS}

_SEED_FILES = (
    "systematic_fake_ref.fa",
    "systematic_fake_ref.fa.fai",
    "systematic_fake_ref.dict",
    "fake.bam",
    "fake.bam.bai",
    "fake.cram",
    "fake.cram.crai",
    "fake.vcf.gz",
    "fake.vcf.gz.tbi",
    "dummy_snps.tab.gz",
    "dummy_snps.tab.gz.tbi",
    "GRCh38_to_GRCh37.chain.gz",
)


def _resolve_regular_tool(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved(
    exe: str, expected: Path | None, env: dict[str, str] | None = None
) -> bool:
    if expected is None:
        return False
    try:
        has_sep = os.sep in exe or (os.altsep is not None and os.altsep in exe)
        path_env = env.get("PATH") if env is not None else None
        candidate = exe if has_sep else shutil.which(exe, path=path_env)
        return bool(candidate) and Path(candidate).resolve() == expected
    except OSError:
        return False


def _run_pysam_tool(
    cmd: list[str],
    *,
    samtools_path: Path | None,
    bcftools_path: Path | None,
    tabix_path: Path | None,
    allow_samtools_header: bool,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    args = cmd[1:]
    if args[0] == "--version":
        return None

    if _matches_resolved(cmd[0], samtools_path, env):
        if (
            allow_samtools_header
            and len(args) == 3
            and args[0] == "view"
            and args[1] == "-H"
        ):
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            mode = "rc" if target.lower().endswith(".cram") else "rb"
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, mode, check_sq=False) as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 2 and args[0] == "idxstats":
            target = args[1]
            if (
                target == "-"
                or not Path(target).is_file()
                or not (
                    Path(f"{target}.bai").is_file()
                    or Path(target).with_suffix(".bai").is_file()
                )
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, "rb") as af:
                        stats = af.get_index_statistics()
                        lines = [
                            f"{s.contig}\t{af.get_reference_length(s.contig)}"
                            f"\t{s.mapped}\t{s.unmapped}\n"
                            for s in stats
                        ]
                        lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 2 and args[0] == "quickcheck":
            target = args[1]
            if target == "-" or not Path(target).is_file():
                return None
            mode = "rc" if target.lower().endswith(".cram") else "rb"
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, mode, check_sq=False):
                        return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 2 and args[0] == "faidx":
            target = args[1]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.faidx(target)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 3 and args[0] == "faidx" and not args[1].startswith("-"):
            target, region = args[1], args[2]
            if target == "-" or not Path(target).is_file() or region.startswith("-"):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.FastaFile(target) as ff:
                        contig = region.split(":", 1)[0]
                        if contig not in ff.references:
                            return (
                                1,
                                f">{region}\n",
                                f"[faidx] Failed to fetch sequence in {region}\n",
                            )
                        seq = ff.fetch(region=region)
                    return (0, f">{region}\n{seq}\n", "")
                except (OSError, ValueError, KeyError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_resolved(cmd[0], bcftools_path, env):
        if (len(args) == 3 and args[0] == "view" and args[1] == "-h") or (
            len(args) == 4
            and args[0] == "view"
            and args[1] == "--no-version"
            and args[2] == "-h"
        ):
            target = args[-1]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 3 and args[0] == "query" and args[1] == "-l":
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                    out = "\n".join(samples) + "\n" if samples else ""
                    return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if len(args) == 3 and args[0] == "index" and args[1] in ("-s", "--nrecords"):
            target = args[2]
            if (
                target == "-"
                or not Path(target).is_file()
                or not Path(f"{target}.tbi").is_file()
                or Path(f"{target}.csi").is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    if args[1] == "--nrecords":
                        with _pysam.TabixFile(target) as tbx:
                            total = sum(
                                sum(1 for _ in tbx.fetch(chrom))
                                for chrom in tbx.contigs
                            )
                        return (0, f"{total}\n", "")
                    with (
                        _pysam.VariantFile(target) as vf,
                        _pysam.TabixFile(target) as tbx,
                    ):
                        lines = []
                        for chrom in tbx.contigs:
                            count = sum(1 for _ in tbx.fetch(chrom))
                            if count <= 0:
                                continue
                            contig = vf.header.contigs.get(chrom)
                            length = (
                                str(contig.length)
                                if contig is not None and contig.length is not None
                                else "."
                            )
                            lines.append(f"{chrom}\t{length}\t{count}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_resolved(cmd[0], tabix_path, env):
        if len(args) == 2 and args[0] == "-l":
            target = args[1]
            if not Path(target).is_file() or not Path(f"{target}.tbi").is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.TabixFile(target) as tbx:
                        contigs = list(tbx.contigs)
                    out = "\n".join(contigs) + "\n" if contigs else ""
                    return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if args in (["-f", "-p", "vcf", args[-1]], ["-p", "vcf", args[-1]]):
            target = args[-1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(target, preset="vcf", force=args[0] == "-f")
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        if (len(args) == 8 and args[:7] == ["-f", "-s", "1", "-b", "2", "-e", "2"]) or (
            len(args) == 5 and args[:4] == ["-f", "-s1", "-b2", "-e2"]
        ):
            target = args[-1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(
                        target, seq_col=0, start_col=1, end_col=1, force=True
                    )
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
    return None


def _install_pysam_spawn_hook(
    monkeypatch: pytest.MonkeyPatch, *, allow_samtools_header: bool
) -> None:
    if _pysam is None:
        return
    samtools_path = _resolve_regular_tool("samtools")
    bcftools_path = _resolve_regular_tool("bcftools")
    tabix_path = _resolve_regular_tool("tabix")
    if samtools_path is None and bcftools_path is None and tabix_path is None:
        return

    prev_spawn = process_registry.ProcessRegistry.spawn
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[subprocess.Popen[Any]]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            prev_terminate(real)

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        if same_cwd and stdin in (None, subprocess.DEVNULL):
            result = _run_pysam_tool(
                cmd_list,
                samtools_path=samtools_path,
                bcftools_path=bcftools_path,
                tabix_path=tabix_path,
                allow_samtools_header=allow_samtools_header,
                env=kwargs.get("env"),
            )
            if result is not None:
                code, stdout_text, stderr_text = result
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                stdout_target = kwargs.get("stdout")
                stderr_target = kwargs.get("stderr")
                if stderr_target == subprocess.STDOUT:
                    stdout_text += stderr_text
                    stderr_text = ""
                    stderr_target = None
                out_stream, out_data = _deliver_stream(
                    stdout_target, stdout_text, text=text, fallback_stream=None
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target, stderr_text, text=text, fallback_stream=None
                )
                proc = _CompletedProcess(
                    cmd_list,
                    code,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
                proc.pid = -1
                return proc
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(autouse=True)
def _fast_systematic_runtime(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cache lazy CLI parser and accelerate read-only htslib/samtools queries."""

    def _cached_build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=lazy)
        return _cached_lazy_parser()

    monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)
    # Preserve real samtools view -H execution for bam identify header tests.
    _install_pysam_spawn_hook(
        monkeypatch, allow_samtools_header="test_bam_identify" not in request.node.name
    )


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _ensure_shared_wgsextractd(tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    """Compile wgsextractd once per pytest session across xdist workers under basetemp."""
    for env_key in ("WGSE_DAEMON_BIN", "WGSEXTRACTD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            return Path(raw)
    if serve_cmd.find_wgsextractd() is not None:
        return None
    go_bin = shutil.which("go")
    if not go_bin or not (DAEMON_DIR / "go.mod").is_file():
        return None

    binary_name = "wgsextractd.exe" if sys.platform == "win32" else "wgsextractd"
    cache_dir = shared_basetemp_cache(tmp_path_factory, "systematic-wgsextractd")
    root = cache_dir / "bin"
    dest = root / binary_name
    marker = root / "complete"
    if marker.is_file() and dest.is_file():
        return dest

    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / f"bin.{os.getpid()}.staging"
    with build_lock(str(root) + ".lock"):
        if marker.is_file() and dest.is_file():
            return dest
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        staged_bin = staging / binary_name
        build_env = {**os.environ, "CGO_ENABLED": "0", "GOPROXY": "off"}
        for key, value in _HOST_GO_ENV.items():
            if value is None:
                build_env.pop(key, None)
            else:
                build_env[key] = value
        result = subprocess.run(
            [go_bin, "build", "-o", str(staged_bin), "./cmd/wgsextractd"],
            cwd=DAEMON_DIR,
            env=build_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if result.returncode == 0 and staged_bin.is_file():
            (staging / "complete").touch()
            staging.rename(root)
            return dest
        shutil.rmtree(staging, ignore_errors=True)
        return None


def _ensure_fake_data_seed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the immutable synthetic genomics dataset once per session across workers."""
    cache_dir = shared_basetemp_cache(tmp_path_factory, "systematic-genomics")
    root = cache_dir / "seed-hg38-0.5x"
    marker = root / "complete"
    if marker.is_file() and all((root / name).is_file() for name in _SEED_FILES):
        return root

    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = cache_dir / f"seed-hg38-0.5x.{os.getpid()}.staging"
    with build_lock(str(root) + ".lock"):
        if marker.is_file() and all((root / name).is_file() for name in _SEED_FILES):
            return root
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        outdir = str(staging)
        ref_path = os.path.join(outdir, "systematic_fake_ref.fa")

        with pytest.MonkeyPatch.context() as mp:
            _install_pysam_spawn_hook(mp, allow_samtools_header=True)
            rc, stdout, stderr = run_cli_in_process(
                [
                    "qc",
                    "fake-data",
                    "--outdir",
                    outdir,
                    "--ref",
                    ref_path,
                    "--build",
                    "hg38",
                    "--coverage",
                    "0.5",
                    "--type",
                    "bam,cram,vcf",
                    "--seed",
                    "123",
                ]
            )
        assert rc == 0, (
            f"Fake data generation failed. STDOUT: {stdout}\nSTDERR: {stderr}"
        )
        assert os.path.exists(ref_path), f"Fake reference was not created at {ref_path}"

        # Generate a dummy SNP tab for microarray testing
        fast_tabix_tsv(
            staging / "dummy_snps.tab.gz",
            "#CHROM\tPOS\tID\tREF\tALT\n"
            "chr1\t1000\trs123\tA\tG\n"
            "chrM\t100\trs456\tC\tT\n"
            "chrY\t500\trs789\tG\tA\n",
        )

        if not os.path.exists(ref_path + ".fai"):
            run_command(["samtools", "faidx", ref_path], check=True)
        run_command(
            [
                "samtools",
                "dict",
                "-a",
                "GRCh38",
                "-o",
                ref_path.removesuffix(".fa") + ".dict",
                ref_path,
            ],
            check=True,
        )
        with (
            open(ref_path + ".fai", encoding="utf-8") as fai,
            gzip.open(
                os.path.join(outdir, "GRCh38_to_GRCh37.chain.gz"),
                "wt",
                encoding="utf-8",
            ) as chain,
        ):
            for index, line in enumerate(fai, start=1):
                name, length = line.split("\t")[:2]
                chain.write(
                    f"chain 1000 {name} {length} + 0 {length} "
                    f"{name} {length} + 0 {length} {index}\n{length}\n\n"
                )
        (staging / "complete").touch()
        staging.rename(root)
    return root


@pytest.fixture(scope="module")
def fake_data_dir(tmp_path_factory):
    """Fixture providing a writable per-worker copy of the shared fake genomics data."""
    seed = _ensure_fake_data_seed(tmp_path_factory)
    tmp_dir = tmp_path_factory.mktemp("systematic_data")
    for name in _SEED_FILES:
        _link_or_copy(seed / name, tmp_dir / name)
    outdir = str(tmp_dir)
    rc, stdout, stderr = run_cli_in_process(
        ["sample", "set", "--input", os.path.join(outdir, "fake.bam"), "--sex", "Male"]
    )
    assert rc == 0, f"Declaring fixture sex failed: {stdout}\n{stderr}"
    return outdir


@pytest.fixture(scope="module")
def _guided_export_server(
    tmp_path_factory: pytest.TempPathFactory, fake_data_dir: str
) -> Iterator[tuple[Client, Path]]:
    """Share one real wgsextractd daemon across the guided DNA export test cases."""
    source = Path(fake_data_dir)
    work_root = tmp_path_factory.mktemp("guided_export_work")
    daemon_state = tmp_path_factory.mktemp("guided_export_daemon")
    shared_bin = _ensure_shared_wgsextractd(tmp_path_factory)
    prev_env = os.environ.get("WGSE_DAEMON_BIN")
    if shared_bin is not None and not prev_env:
        os.environ["WGSE_DAEMON_BIN"] = str(shared_bin)
    try:
        with _serve(daemon_state, [source, work_root]) as client:
            yield client, work_root
    finally:
        if shared_bin is not None and not prev_env:
            os.environ.pop("WGSE_DAEMON_BIN", None)


def test_info_detailed(fake_data_dir):
    """Test 'info --detailed' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    rc, stdout, stderr = run_cli_in_process(["info", "--detailed", "--input", bam_path])
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    assert "Reference Genome" in stdout
    # Heuristic check for BAM info
    assert "BAM" in stdout or "BAM" in stderr
    # Should detect hg38 (from the MD5 sig or chromosome names)
    assert "hg38" in stdout.lower() or "grch38" in stdout.lower()


def test_bam_identify(fake_data_dir):
    """Test 'bam identify' on generated BAM and CRAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    rc, stdout, stderr = run_cli_in_process(["bam", "identify", "--input", bam_path])
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    assert "MD5 Signature" in stdout or "MD5 Signature" in stderr

    cram_path = os.path.join(fake_data_dir, "fake.cram")
    # Identify might need --ref for CRAM to get header if not in cache,
    # but fake-data puts it in RG or CO which is usually visible.
    rc, stdout, stderr = run_cli_in_process(["bam", "identify", "--input", cram_path])
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    assert "MD5 Signature" in stdout or "MD5 Signature" in stderr
    assert "@SQ\t" not in stdout


@pytest.mark.parametrize("name", ["fake.bam", "fake.cram"])
def test_bam_identify_header(fake_data_dir, name):
    """--header prints the whole header, a CRAM's without its reference."""
    path = os.path.join(fake_data_dir, name)
    rc, stdout, stderr = run_cli_in_process(
        ["bam", "identify", "--input", path, "--header"]
    )
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    lines = stdout.splitlines()
    assert any(line.startswith("@HD\t") for line in lines)
    assert sum(line.startswith("@SQ\tSN:") for line in lines) >= 24
    # samtools adds no @PG line of its own for this view.
    assert not any("view -H" in line for line in lines)


def test_extract_mito_vcf(fake_data_dir):
    """Test 'call mt' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")

    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "mt",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
            "--threads",
            "1",
        ]
    )
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"

    found_vcf = False
    for f in os.listdir(fake_data_dir):
        # Result filename usually contains MT or chrM and .vcf.gz
        if ("MT" in f or "chrM" in f) and f.endswith(".vcf.gz") and "temp" not in f:
            vcf_file = os.path.join(fake_data_dir, f)
            assert verify_vcf(vcf_file, allow_empty=True)
            found_vcf = True
            break
    assert found_vcf, f"Mito VCF not found. Files: {os.listdir(fake_data_dir)}"


def test_extract_ydna_vcf(fake_data_dir):
    """Test 'call y' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")

    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "y",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
            "--threads",
            "1",
        ]
    )
    assert rc == 0, f"STDOUT: {stdout}\nSTDERR: {stderr}"
    found_vcf = False
    for f in os.listdir(fake_data_dir):
        if ("_Y" in f or "chrY" in f) and f.endswith(".vcf.gz") and "temp" not in f:
            vcf_file = os.path.join(fake_data_dir, f)
            assert verify_vcf(vcf_file, allow_empty=True)
            found_vcf = True
            break
    assert found_vcf, f"Y-DNA VCF not found. Files: {os.listdir(fake_data_dir)}"


def test_vcf_snp_indel(fake_data_dir):
    """Test 'call small' and 'call small --variants indel' on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")
    # Cover autosome, chrX, chrY, and chrM under GRCh38 ploidy without scanning
    # all 26 chromosomes of the 12 MB synthetic reference twice.
    regions = "chr1:1-20000,chrX:1-20000,chrY:1-20000,chrM:1-5000"

    # Run VCF SNP
    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "small",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
            "--ploidy",
            "GRCh38",
            "--region",
            regions,
            "--threads",
            "1",
        ]
    )
    assert rc == 0, f"VCF SNP failed. STDOUT: {stdout}\nSTDERR: {stderr}"
    assert os.path.exists(os.path.join(fake_data_dir, "fake_snp.vcf.gz"))

    # Run VCF Indel
    rc, stdout, stderr = run_cli_in_process(
        [
            "call",
            "small",
            "--variants",
            "indel",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--outdir",
            fake_data_dir,
            "--ploidy",
            "GRCh38",
            "--region",
            regions,
            "--threads",
            "1",
        ]
    )
    assert rc == 0, f"VCF Indel failed. STDOUT: {stdout}\nSTDERR: {stderr}"
    assert os.path.exists(os.path.join(fake_data_dir, "fake_indel.vcf.gz"))


def test_microarray_generation(fake_data_dir):
    """Test 'microarray' command on generated BAM."""
    bam_path = os.path.join(fake_data_dir, "fake.bam")
    ref_path = os.path.join(fake_data_dir, "systematic_fake_ref.fa")
    snp_tab = os.path.join(fake_data_dir, "dummy_snps.tab.gz")

    rc, stdout, stderr = run_cli_in_process(
        [
            "microarray",
            "--input",
            bam_path,
            "--ref",
            ref_path,
            "--ref-vcf-tab",
            snp_tab,
            "--outdir",
            fake_data_dir,
            "--formats",
            "23andme_v5",
        ]
    )
    # Microarray might fail if it can't find templates, but let's see if the VCF part works
    assert rc == 0 or "Failed to generate 23andMe_V5" in stderr, (
        f"STDOUT: {stdout}\nSTDERR: {stderr}"
    )

    # CombinedKit.txt is always produced if variant calling worked
    assert os.path.exists(os.path.join(fake_data_dir, "fake_CombinedKit.txt")), (
        f"CombinedKit.txt not found. STDOUT: {stdout}\nSTDERR: {stderr}"
    )


@pytest.mark.parametrize("extension", ["bam", "cram", "vcf.gz"])
def test_1992_guided_dna_export_receives_a_real_job_and_kit(
    fake_data_dir: str,
    _guided_export_server: tuple[Client, Path],
    extension: str,
) -> None:
    client, work_root = _guided_export_server
    source = Path(fake_data_dir)
    outdir = work_root / extension.replace(".", "_")
    outdir.mkdir(parents=True, exist_ok=True)
    active_source = source
    formats = "all"
    if extension == "bam":
        formats = "23andme_v5"
        active_source = outdir / "source"
        active_source.mkdir(parents=True, exist_ok=True)
        for name in (*_SEED_FILES, "wgsextract.sample.toml"):
            src_file = source / name
            if src_file.is_file():
                _link_or_copy(src_file, active_source / name)
        templates = active_source / "raw_file_templates"
        (templates / "head").mkdir(parents=True)
        (templates / "body").mkdir()
        (templates / "head" / "23andMe_V5.txt").write_text(
            "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8"
        )
        (templates / "body" / "23andMe_V5_1.txt").write_text(
            "rs123\t1\t1000\n", encoding="utf-8"
        )
        (templates / "body" / "23andMe_V5_2.txt").write_text(
            "rs456\tMT\t100\n", encoding="utf-8"
        )
    input_path = active_source / f"fake.{extension}"
    if extension == "cram":
        status, declared = client.request(
            "POST",
            "/ops/sample/set?wait=30",
            {"input": str(input_path), "sex": "Male"},
        )
        assert status == 200 and declared["status"] == "succeeded", declared
    status, op = client.request("GET", "/ops/microarray")
    assert status == 200 and "formats" in op["params"]["properties"]
    status, queued = client.request(
        "POST",
        "/ops/microarray",
        {
            "input": str(input_path),
            "formats": formats,
            "ref": str(active_source / "systematic_fake_ref.fa"),
            "ref_vcf_tab": str(active_source / "dummy_snps.tab.gz"),
            "outdir": str(outdir),
            "threads": 1,
        },
    )
    assert status == 202
    status, job = client.request("GET", f"/jobs/{queued['id']}?wait=60")

    assert status == 200 and job["status"] == "succeeded", job
    kit = next(
        item for item in job["result"]["outputs"] if item["role"] == "combined_kit"
    )
    assert "rs456" in Path(kit["path"]).read_text(encoding="utf-8")
    if extension == "bam":
        vendor = next(
            item for item in job["result"]["outputs"] if item["role"] == "vendor_kit"
        )
        assert "rs123" in kit_text(vendor["path"])


def test_qc_vcf(fake_data_dir):
    """Test 'qc vcf' on generated VCF."""
    vcf_path = os.path.join(fake_data_dir, "fake.vcf.gz")
    rc, stdout, stderr = run_cli_in_process(
        ["qc", "vcf", "--input", vcf_path, "--outdir", fake_data_dir]
    )
    assert rc == 0, f"QC VCF failed. STDOUT: {stdout}\nSTDERR: {stderr}"
    assert os.path.exists(os.path.join(fake_data_dir, "fake.vcf.gz.vcfstats.txt"))
