"""Offline validation and JVM-boundary tests for #1117's NEON PairHMM."""

import array
import json
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fake_tool_launchers import expose_tool_fakes, python_tool
from tests.fakes.in_process_cli import (
    _CompletedProcess,
    _deliver_stream,
    run_cli_in_process,
)
from tests.htslib_helpers import require_runnable, sam_to_bam, vcf_calls, write_fasta
from tests.process_memory import module_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import cached_lazy_parser
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.api._specs.call_variants import VcfGatkParams
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import (
    native_host,
    native_pairhmm,
    process_registry,
    windows_arm64,
)
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.native_pairhmm import neon_pairhmm_command
from wgsextract_cli.core.utils import UsageError, run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
_THIS_FILE = Path(__file__).resolve()
_PARSER_LOCK = threading.Lock()
_PYSAM_LOCK = threading.Lock()
_REAL_BUILD_PARSER = cli_parser.build_parser
_RUNNABLE_VERIFIED = False
_NEON_ASSETS_CACHE: dict[Path, Path] = module_cache(__name__)


@pytest.fixture(autouse=True)
def _fast_neon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    cached_lazy_parser()

    def _build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=False)
        with _PARSER_LOCK:
            saved = cli_parser.build_parser
            cli_parser.build_parser = _REAL_BUILD_PARSER
            try:
                return cached_lazy_parser()
            finally:
                cli_parser.build_parser = saved

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)


@contextmanager
def _guard_terminate_trees() -> Iterator[None]:
    """Filter synthetic pid <= 0 handles across all wgsextract_cli.* aliases."""
    orig = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            orig(real)

    def _project_modules() -> list[Any]:
        return [
            mod
            for name, mod in list(sys.modules.items())
            if mod is not None
            and (name == "wgsextract_cli" or name.startswith("wgsextract_cli."))
        ]

    for mod in _project_modules():
        if getattr(mod, "terminate_trees", None) is orig:
            mod.terminate_trees = _safe_terminate
    try:
        yield
    finally:
        for mod in _project_modules():
            if getattr(mod, "terminate_trees", None) is _safe_terminate:
                mod.terminate_trees = orig


@pytest.fixture
def apple_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: None)
    host = SimpleNamespace(platform="darwin")
    arch = SimpleNamespace(machine=lambda: "arm64")
    for module in (native_pairhmm, native_host):
        monkeypatch.setattr(module, "sys", host)
        monkeypatch.setattr(module, "platform", arch)


def sidecar(tmp_path: Path, *, complete: bool = True, **metadata: object) -> Path:
    gatk = tmp_path / "gatk.jar"
    with zipfile.ZipFile(gatk, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Implementation-Version: 4.6.2.0\n")
    path = tmp_path / "neon.jar"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/wgse-pairhmm.json",
            json.dumps(
                {
                    "schema": 1,
                    "gatk": "4.6.2.0",
                    "gkl": "0.8.11",
                    "backend": "neon",
                    "java": sys.executable,
                    "gatk_jar": str(gatk),
                    **metadata,
                }
            ),
        )
        if complete:
            for name in ("utils", "pairhmm", "pairhmm_omp"):
                archive.writestr(
                    f"com/intel/gkl/native/darwin-aarch64/libgkl_{name}.dylib",
                    b"fixture",
                )
            for name in (
                "NativeLibraryLoader",
                "IntelGKLUtils",
                "pairhmm/IntelPairHmm",
                "pairhmm/IntelPairHmmOMP",
            ):
                archive.writestr(f"com/intel/gkl/{name}.class", b"fixture")
    return path


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("kind", ["missing", "corrupt", "incomplete", "metadata"])
def test_1117_invalid_native_input_errors_without_fetching(
    tmp_path: Path, kind: str
) -> None:
    path = tmp_path / "neon.jar"
    if kind == "corrupt":
        path.write_bytes(b"not a jar")
    elif kind == "incomplete":
        sidecar(tmp_path, complete=False)
    elif kind == "metadata":
        sidecar(tmp_path, backend="cuda")
    before = sorted(tmp_path.iterdir())
    with pytest.raises(UsageError, match="nothing is installed or downloaded"):
        neon_pairhmm_command(path, "4.6.2.0")
    assert sorted(tmp_path.iterdir()) == before


@pytest.mark.usefixtures("apple_silicon")
def test_1117_wrong_gatk_cannot_silently_run_an_incompatible_binding(
    tmp_path: Path,
) -> None:
    with pytest.raises(UsageError, match="requires GATK 4.6.2.0"):
        neon_pairhmm_command(sidecar(tmp_path), "4.7.0.0")


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("key", ["java", "gatk_jar"])
def test_1117_moved_build_dependencies_ask_for_rebuild(
    tmp_path: Path, key: str
) -> None:
    missing = str(tmp_path / "no-longer-installed")
    path = (
        sidecar(tmp_path, java=missing)
        if key == "java"
        else sidecar(tmp_path, gatk_jar=missing)
    )
    with pytest.raises(UsageError, match="Rebuild the sidecar"):
        neon_pairhmm_command(path, "4.6.2.0")


def test_1117_neon_cannot_run_on_an_intel_mac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(native_pairhmm, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(
        native_pairhmm, "platform", SimpleNamespace(machine=lambda: "x86_64")
    )
    with pytest.raises(UsageError, match="requires macOS Apple Silicon"):
        neon_pairhmm_command(tmp_path / "neon.jar", "4.6.2.0")


@pytest.mark.parametrize("mode", ["gpu", "scatter"])
def test_1117_opt_in_cannot_silently_choose_another_likelihood_engine(
    mode: str,
) -> None:
    with pytest.raises(UsageError, match="cannot be combined"):
        VcfGatkParams(
            input=Path("reads.bam"),
            pair_hmm_neon=Path("neon.jar"),
            gpu=mode == "gpu",
            scatter=mode == "scatter",
        )


def _write_indexed_fasta_direct(path: Path, seqs: Mapping[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    fai_lines: list[str] = []
    with path.open("wb") as stream:
        for name, seq in seqs.items():
            header = f">{name}\n".encode()
            body = seq.encode("ascii")
            stream.write(header)
            offset += len(header)
            fai_lines.append(
                f"{name}\t{len(body)}\t{offset}\t{len(body)}\t{len(body) + 1}\n"
            )
            stream.write(body)
            stream.write(b"\n")
            offset += len(body) + 1
    Path(f"{path}.fai").write_text("".join(fai_lines), encoding="utf-8")
    return path


def _write_single_read_bam(
    bam_path: Path,
    *,
    platform: str,
    seq: str,
    flow_order: str | None = None,
    ultima_tags: bool = False,
) -> Path:
    if _pysam is not None:
        rg: dict[str, str] = {"ID": "rg", "SM": "S", "PL": platform}
        if flow_order is not None:
            rg["FO"] = flow_order
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": 200}],
            "RG": [rg],
        }
        with _PYSAM_LOCK:
            with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = "read"
                seg.flag = 0
                seg.reference_id = 0
                seg.reference_start = 0
                seg.mapping_quality = 60
                seg.cigartuples = [(0, len(seq))]
                seg.query_sequence = seq
                seg.query_qualities = _pysam.qualitystring_to_array("I" * len(seq))
                seg.set_tag("RG", "rg")
                if ultima_tags:
                    seg.set_tag("tp", array.array("b", [0] * len(seq)))
                    seg.set_tag("t0", "I" * len(seq))
                out.write(seg)
            _pysam.index(str(bam_path))
        return bam_path
    rg_line = f"@RG\tID:rg\tSM:S\tPL:{platform}"
    if flow_order is not None:
        rg_line += f"\tFO:{flow_order}"
    extra = f"\ttp:B:c{',0' * len(seq)}\tt0:Z:{'I' * len(seq)}" if ultima_tags else ""
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:200",
            rg_line,
            f"read\t0\tchr1\t1\t60\t{len(seq)}M\t*\t0\t0\t{seq}"
            f"\t{'I' * len(seq)}\tRG:Z:rg{extra}",
        ],
        bam_path,
    )
    return bam_path


def _ensure_neon_assets(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "gatk-neon")
    cached = _NEON_ASSETS_CACHE.get(cache_dir)
    if cached is not None and cached.is_dir():
        return cached
    names = (
        "ref.fa",
        "ref.fa.fai",
        "reads.bam",
        "reads.bam.bai",
        "ultima.bam",
        "ultima.bam.bai",
    )

    def build(root: Path) -> None:
        if _pysam is not None:
            _write_indexed_fasta_direct(root / "ref.fa", {"chr1": "A" * 200})
        else:
            write_fasta(root / "ref.fa", {"chr1": "A" * 200})
        _write_single_read_bam(
            root / "reads.bam",
            platform="ILLUMINA",
            seq=f"{'A' * 49}C{'A' * 50}",
        )
        _write_single_read_bam(
            root / "ultima.bam",
            platform="ULTIMA",
            seq="A" * 100,
            flow_order="TGCA",
            ultima_tags=True,
        )

    result = atomic_fixture_cache(
        cache_dir,
        b"gatk-neon-assets-v2",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=names,
        build=build,
    )
    _NEON_ASSETS_CACHE[cache_dir] = result
    return result


@pytest.fixture(scope="session")
def _fake_gatk_bindir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    bindir = tmp_path_factory.mktemp("gatk-neon-bin")
    python_tool(bindir, "gatk", "print('The Genome Analysis Toolkit v4.6.2.0')")
    return bindir


@pytest.fixture
def neon_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    _fake_gatk_bindir: Path,
) -> tuple[Path, Path]:
    global _RUNNABLE_VERIFIED
    if not _RUNNABLE_VERIFIED:
        require_runnable("samtools", "bcftools", "tabix")
        _RUNNABLE_VERIFIED = True
    assets = _ensure_neon_assets(tmp_path_factory)
    expose_tool_fakes(monkeypatch, _fake_gatk_bindir, "gatk")
    clear_tool_caches()
    ref = tmp_path / "ref.fa"
    bam = tmp_path / "reads.bam"
    shutil.copy2(assets / "ref.fa", ref)
    shutil.copy2(assets / "ref.fa.fai", tmp_path / "ref.fa.fai")
    shutil.copy2(assets / "reads.bam", bam)
    shutil.copy2(assets / "reads.bam.bai", tmp_path / "reads.bam.bai")
    return ref, bam


@pytest.mark.usefixtures("apple_silicon")
def test_1117_cli_keeps_double_precision_threads_and_neon_classpath(
    tmp_path: Path,
    neon_input: tuple[Path, Path],
) -> None:
    ref, bam = neon_input
    args_file = tmp_path / "jvm-args.json"
    vcf_text = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=200>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t50\t.\tA\tC\t60\tPASS\t.\tGT\t1/1\n"
    )
    java = python_tool(
        tmp_path / "jvm",
        "java",
        f"""\
import json, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
Path({str(args_file)!r}).write_text(json.dumps(args))
output = args[args.index("-O") + 1]
vcf = Path(output + ".vcf")
vcf.write_text({vcf_text!r})
subprocess.run(["bcftools", "view", "-Oz", "-o", output, str(vcf)], check=True)
vcf.unlink()
""",
    )
    jar = sidecar(tmp_path, java=str(java))
    out = tmp_path / "out"
    with ExitStack() as stack:
        if _pysam is not None:
            stack.enter_context(_guard_terminate_trees())
            java_resolved = java.resolve()
            prev_spawn = process_registry.ProcessRegistry.spawn

            def _spawn(
                self: process_registry.ProcessRegistry,
                name: str,
                cmd: Sequence[Any],
                *,
                factory: Any = None,
                **kwargs: Any,
            ) -> Any:
                if (
                    not kwargs.get("shell")
                    and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                    and isinstance(cmd, (list, tuple))
                    and cmd
                    and isinstance(cmd[0], str)
                ):
                    env = kwargs.get("env")
                    if env is None or isinstance(env, Mapping):
                        executable = cmd[0]
                        if os.path.isabs(executable):
                            try:
                                matched = Path(executable).resolve() == java_resolved
                            except OSError:
                                matched = False
                            cmd_list = [str(part) for part in cmd]
                            if (
                                matched
                                and "-O" in cmd_list
                                and cmd_list.index("-O") + 1 < len(cmd_list)
                            ):
                                argv = cmd_list[1:]
                                args_file.write_text(json.dumps(argv), encoding="utf-8")
                                output = argv[argv.index("-O") + 1]
                                with _PYSAM_LOCK:
                                    with _pysam.BGZFile(output, "wb") as sink:
                                        sink.write(vcf_text.encode("utf-8"))
                                text_mode = bool(
                                    kwargs.get("text")
                                    or kwargs.get("encoding")
                                    or kwargs.get("universal_newlines")
                                )
                                out_stream, out_data = _deliver_stream(
                                    kwargs.get("stdout"),
                                    "",
                                    text=text_mode,
                                    fallback_stream=None,
                                )
                                err_stream, err_data = _deliver_stream(
                                    None
                                    if kwargs.get("stderr") == subprocess.STDOUT
                                    else kwargs.get("stderr"),
                                    "",
                                    text=text_mode,
                                    fallback_stream=None,
                                )
                                return _CompletedProcess(
                                    cmd_list,
                                    0,
                                    out_stream,
                                    err_stream,
                                    stdout_data=out_data,
                                    stderr_data=err_data,
                                )
                return prev_spawn(self, name, cmd, factory=factory, **kwargs)

            process_registry.ProcessRegistry.spawn = _spawn  # type: ignore[method-assign]
            stack.callback(
                setattr, process_registry.ProcessRegistry, "spawn", prev_spawn
            )
        code, stdout, stderr = run_cli_in_process(
            [
                "call",
                "small",
                "--caller",
                "gatk",
                "--input",
                str(bam),
                "--ref",
                str(ref),
                "--outdir",
                str(out),
                "--pair-hmm-neon",
                str(jar),
                "--threads",
                "3",
                "--reference-evidence",
                "none",
                "--qc-min-depth",
                "0",
                "--json",
            ]
        )
    assert code == 0, stderr
    result = json.loads(stdout)
    assert result["status"] == "ok"
    assert vcf_calls(out / "reads_snp.indel.gatk.vcf.gz") == [
        ("chr1", "50", "A", "C", "1/1")
    ]
    args = json.loads(args_file.read_text(encoding="utf-8"))
    # contract: double precision prevents the observed reference-block DP regression.
    assert args[args.index("--native-pair-hmm-use-double-precision") + 1] == "true"
    # contract: native PairHMM must honor the CLI's thread budget.
    assert args[args.index("--native-pair-hmm-threads") + 1] == "3"
    # contract: NEON's GKL overlay must precede GATK's bundled Java classes.
    assert args[args.index("-cp") + 1].split(os.pathsep) == [
        str(jar),
        str(tmp_path / "gatk.jar"),
    ]


@pytest.mark.usefixtures("apple_silicon")
def test_1117_invalid_sidecar_fails_before_cram_reindex(
    tmp_path: Path,
    neon_input: tuple[Path, Path],
) -> None:
    ref, bam = neon_input
    cram = tmp_path / "reads.cram"
    run_command(["samtools", "view", "-C", "-T", str(ref), "-o", str(cram), str(bam)])
    index = Path(str(cram) + ".crai")
    index.write_text("-1\t0\t100\t0\t0\t100\n", encoding="utf-8")
    jar = tmp_path / "invalid.jar"
    jar.write_bytes(b"not a jar")
    code, _stdout, stderr = run_cli_in_process(
        [
            "call",
            "small",
            "--caller",
            "gatk",
            "--input",
            str(cram),
            "--ref",
            str(ref),
            "--outdir",
            str(tmp_path / "out"),
            "--pair-hmm-neon",
            str(jar),
            "--json",
        ]
    )
    assert code != 0
    assert "sidecar" in stderr
    assert "indexing the CRAM again" not in stderr
    assert not (tmp_path / "ref.dict").exists()
    assert index.read_text(encoding="utf-8") == "-1\t0\t100\t0\t0\t100\n"


@pytest.mark.usefixtures("apple_silicon")
def test_1117_flow_aware_ultima_rejected_before_input_preparation(
    tmp_path: Path,
    neon_input: tuple[Path, Path],
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    ref, _bam = neon_input
    assets = _ensure_neon_assets(tmp_path_factory)
    bam = tmp_path / "ultima.bam"
    shutil.copy2(assets / "ultima.bam", bam)
    shutil.copy2(assets / "ultima.bam.bai", tmp_path / "ultima.bam.bai")
    jar = sidecar(tmp_path)
    code, _stdout, stderr = run_cli_in_process(
        [
            "call",
            "small",
            "--caller",
            "gatk",
            "--input",
            str(bam),
            "--ref",
            str(ref),
            "--outdir",
            str(tmp_path / "out"),
            "--pair-hmm-neon",
            str(jar),
            "--json",
        ]
    )
    assert code != 0
    assert "flow likelihood model" in stderr
    assert not (tmp_path / "ref.dict").exists()
