import json
import os
import platform
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fake_tool_launchers import python_tool
from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, snp_sample, vcf_calls
from tests.prepared_data import cacheable_tool
from tests.test_caller_ploidy import sex_par as sex_par
from tests.test_caller_ploidy_review import _sample
from tests.test_clair3 import DORADO_RG, make_model
from tests.test_clair3 import clair3_gpu as clair3_gpu
from tests.test_clair3 import fake_clair3 as fake_clair3
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands.vcf import clair3
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.utils import UsageError, WGSExtractError

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
_THIS_FILE = Path(__file__).resolve()


@pytest.fixture(autouse=True)
def _fast_caller_env(monkeypatch: pytest.MonkeyPatch) -> None:
    resolved_tools: dict[str, Path] = {}
    for tool_name in ("bcftools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and cacheable_tool(configured):
            try:
                resolved_tools[tool_name] = Path(configured).resolve()
            except OSError:
                pass
    install_in_process_caller_fakes(monkeypatch)
    caller_spawn = process_registry.ProcessRegistry.spawn
    if resolved_tools:
        install_fast_htslib_queries(monkeypatch)
        htslib_spawn = process_registry.ProcessRegistry.spawn
    else:
        htslib_spawn = caller_spawn

    def _matches_preresolved(exe: str) -> bool:
        try:
            has_sep = (
                os.sep in exe
                or "/" in exe
                or (os.altsep is not None and os.altsep in exe)
            )
            candidate = exe if has_sep else shutil.which(exe)
            if not candidate:
                return False
            resolved = Path(candidate).resolve()
        except OSError:
            return False
        return resolved in resolved_tools.values()

    if htslib_spawn is not caller_spawn:

        def _safe_spawn(
            self: process_registry.ProcessRegistry,
            name: str,
            cmd: Sequence[str],
            *,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            cmd_list = [str(part) for part in cmd]
            if len(cmd_list) < 2 or cmd_list[1:] == ["--version"]:
                return caller_spawn(self, name, cmd, factory=factory, **kwargs)
            exe = cmd_list[0]
            env = kwargs.get("env")
            if env is not None and not Path(exe).is_absolute():
                env_path = env.get("PATH")
                if env_path is None and os.name == "nt":
                    env_path = next(
                        (v for k, v in env.items() if k.upper() == "PATH"), None
                    )
                if env_path != os.environ.get("PATH"):
                    return caller_spawn(self, name, cmd, factory=factory, **kwargs)
            if not _matches_preresolved(exe):
                return caller_spawn(self, name, cmd, factory=factory, **kwargs)
            if len(cmd_list) == 5 and cmd_list[1:4] == ["view", "-h", "--no-version"]:
                cmd = [cmd_list[0], "view", "--no-version", "-h", cmd_list[4]]
            return htslib_spawn(self, name, cmd, factory=factory, **kwargs)

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _safe_spawn)

    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [p for p in processes if getattr(p, "pid", 0) > 0]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)


def run_wgsextract(*argv: str) -> None:
    fast_run_wgsextract(*argv)


def _fast_vcf_calls(vcf: str | Path) -> list[tuple[str, ...]]:
    if _pysam is None:
        return vcf_calls(vcf)
    rows: list[tuple[str, ...]] = []
    with _pysam.VariantFile(str(vcf)) as vf:
        for rec in vf:
            alt_str = ",".join(rec.alts) if rec.alts else "."
            sample = next(iter(rec.samples.values()))
            alleles = sample.get("GT")
            sep = "|" if sample.phased else "/"
            gt = (
                sep.join("." if a is None else str(a) for a in alleles)
                if alleles
                else "."
            )
            rows.append((rec.chrom, str(rec.pos), rec.ref, alt_str, gt))
    return rows


def _cached_dorado_sample(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> SimpleNamespace:
    names = (
        "ref.fa",
        "ref.fa.fai",
        "s.bam",
        "s.bam.bai",
        "s.cram",
        "s.cram.crai",
        "calls.json",
    )

    def build(root: Path) -> None:
        built = snp_sample(root, DORADO_RG)
        (root / "calls.json").write_text(
            json.dumps([list(row) for row in built.calls]), encoding="utf-8"
        )

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "clair3-mps"),
        b"dorado-snp-sample-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=names,
        build=build,
    )
    for name in ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai", "s.cram", "s.cram.crai"):
        shutil.copyfile(cached / name, tmp_path / name)
    calls = [
        tuple(row)
        for row in json.loads((cached / "calls.json").read_text(encoding="utf-8"))
    ]
    return SimpleNamespace(
        ref=str(tmp_path / "ref.fa"),
        bam=str(tmp_path / "s.bam"),
        cram=str(tmp_path / "s.cram"),
        calls=calls,
    )


def _cached_sex_sample(
    folder: Path,
    tmp_path_factory: pytest.TempPathFactory,
    names: tuple[str, ...],
    build_name: str,
) -> SimpleNamespace:
    expected = (
        f"{build_name}.fa",
        f"{build_name}.fa.fai",
        f"{build_name}.dict",
        "s.bam",
        "s.bam.bai",
    )

    def build(root: Path) -> None:
        _sample(root / "sample", names, build_name)
        for name in expected:
            shutil.move(str(root / "sample" / name), str(root / name))
        shutil.rmtree(root / "sample")

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "clair3-mps"),
        f"sex-sample-{build_name}-{'-'.join(names)}-v1".encode(),
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=expected,
        build=build,
    )
    folder.mkdir(parents=True, exist_ok=True)
    for name in expected:
        shutil.copyfile(cached / name, folder / name)
    return SimpleNamespace(ref=folder / f"{build_name}.fa", bam=folder / "s.bam")


@pytest.mark.parametrize(
    ("host", "machine", "error", "message"),
    [
        ("darwin", "x86_64", WGSExtractError, "Apple Silicon macOS only"),
        ("linux", "aarch64", UsageError, "x86-64 Linux with an NVIDIA GPU"),
    ],
)
def test_gpu_is_refused_where_clair3_has_no_gpu_build(
    monkeypatch, host, machine, error, message
):
    """#1101: MPS is Apple Silicon only; CUDA still needs x86-64 Linux."""
    monkeypatch.setattr(sys, "platform", host)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    with pytest.raises(error, match=message):
        run_wgsextract(
            "call", "small", "--caller", "clair3", "--input", "reads.bam", "--gpu"
        )


@pytest.fixture
def mps_clair3(tmp_path, monkeypatch, fake_clair3):
    """The slow caller/device boundary; samtools and bcftools remain real."""
    monkeypatch.setattr(clair3, "verify_gpu", clair3.verify_mps)
    state = tmp_path / "device.json"
    state.write_text(
        json.dumps(
            {
                "package": "wgse-clair3",
                "version": "0.1.0",
                "clair3_version": "2.0.5",
                "streaming_mps": 1,
                "mps_available": True,
            }
        ),
        encoding="utf-8",
    )
    tool = fake_clair3.models.parent / "wgse-clair3"
    python_tool(
        tool.parent,
        tool.name,
        f"""
import os, sys
from pathlib import Path
if sys.argv[1:] == ["--wgse-device-check"]:
    text = Path({str(state)!r}).read_text()
    if text == "unusable":
        raise SystemExit(4)
    print(text)
else:
    os.execv({str(tool.parent / "run_clair3.sh")!r},
             [{str(tool.parent / "run_clair3.sh")!r}, *sys.argv[1:]])
""",
    )
    clear_tool_caches()
    return SimpleNamespace(tool=tool, state=state, caller=fake_clair3)


@pytest.mark.parametrize(
    ("state", "message", "code", "kind"),
    [
        (None, "pixi install -e clair3-mps", 3, "missing_dependency"),
        (
            {"package": "unpatched"},
            "WGSE-built wgse-clair3 package",
            3,
            "missing_dependency",
        ),
        ("invalid JSON", "Couldn't check Clair3's MPS build", 3, "missing_dependency"),
        ("unusable", "Couldn't check Clair3's MPS build", 3, "missing_dependency"),
        (
            {
                "package": "wgse-clair3",
                "clair3_version": "2.0.5",
                "streaming_mps": 1,
                "mps_available": False,
            },
            "PyTorch MPS is unavailable",
            1,
            "failure",
        ),
    ],
)
@needs_tools("samtools", "bcftools", "tabix")
def test_1101_mps_refuses_before_work_when_device_or_patch_missing(
    tmp_path,
    tmp_path_factory,
    mps_clair3,
    state,
    message,
    code,
    kind,
    request,
    monkeypatch,
):
    reads = _cached_dorado_sample(tmp_path, tmp_path_factory)
    if state is None:
        mps_clair3.tool.unlink()
        # Also hide a developer's real optional Pixi installation.
        path = os.environ["PATH"]
        request.getfixturevalue("fake_pixi")
        monkeypatch.setenv("PATH", path)
    else:
        mps_clair3.state.write_text(
            state if isinstance(state, str) else json.dumps(state), encoding="utf-8"
        )
    out = tmp_path / "not-created"
    result = api.call.small(
        api.CallSmallParams(
            caller="clair3",
            input=reads.bam,
            ref=reads.ref,
            gpu=True,
            outdir=out,
            no_preflight=True,
        ),
        check=False,
    )
    assert result.exit_code == code
    assert result.error is not None
    assert result.error.kind == kind
    assert message in result.error.message
    assert not list(out.glob("*.vcf.gz"))
    assert not mps_clair3.caller.runs()


@pytest.mark.skipif(
    sys.platform == "win32", reason="Apple Silicon Pixi launchers are Unix scripts"
)
@needs_tools("samtools", "bcftools", "tabix")
def test_1877_mps_uses_bundled_model_from_its_own_environment(
    tmp_path, tmp_path_factory, mps_clair3, request, monkeypatch
):
    """CPU need not be installed to use a model bundled with MPS."""
    path = os.environ["PATH"]
    pixi = request.getfixturevalue("fake_pixi")
    monkeypatch.setenv("PATH", path)
    prefix = pixi.env("clair3-mps", locked=("clair3", "wgse-clair3"))
    moved_tool = prefix / "bin" / mps_clair3.tool.name
    shutil.move(mps_clair3.tool, moved_tool)
    model = make_model(prefix / "bin" / "models", "my_r1041_model")
    clear_tool_caches()

    # Forward fake_pixi's `pixi run ... -e clair3-mps wgse-clair3 ...` directly
    # to the moved fake script so install_in_process_caller_fakes runs it
    # in-process instead of spawning Python -> pixi -> wgse-clair3 -> clair3.
    pixi_exe = pixi.exe.resolve()
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _fast_pixi_mps_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        if len(cmd_list) >= 4 and cmd_list[1] == "run":
            try:
                is_fake_pixi = Path(cmd_list[0]).resolve() == pixi_exe
            except OSError:
                is_fake_pixi = False
            if is_fake_pixi and "wgse-clair3" in cmd_list[2:]:
                idx = cmd_list.index("wgse-clair3", 2)
                if (
                    "--no-install" in cmd_list[2:idx]
                    and "clair3-mps" in cmd_list[2:idx]
                    and (prefix / "conda-meta" / "pixi").is_file()
                    and moved_tool.is_file()
                ):
                    return prev_spawn(
                        self,
                        name,
                        [str(moved_tool), *cmd_list[idx + 1 :]],
                        factory=factory,
                        **kwargs,
                    )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _fast_pixi_mps_spawn)

    reads = _cached_dorado_sample(tmp_path, tmp_path_factory)
    out = tmp_path / "mps-calls"
    result = api.call.small(
        api.CallSmallParams(
            caller="clair3",
            input=reads.bam,
            ref=reads.ref,
            model=model.name,
            gpu=True,
            outdir=out,
        ),
        check=False,
    )
    assert result.status == "ok", result.error
    assert _fast_vcf_calls(out / "s_snp.indel.clair3.vcf.gz") == reads.calls


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("evidence", ["none", "gvcf"])
def test_1101_mps_calls_use_streaming_not_cuda_tensors(
    tmp_path, tmp_path_factory, mps_clair3, evidence
):
    reads = _cached_dorado_sample(tmp_path, tmp_path_factory)
    model = make_model(tmp_path, "my_r1041_model")
    out = tmp_path / "mps calls"
    run_wgsextract(
        "call",
        "small",
        "--caller",
        "clair3",
        "--input",
        reads.bam,
        "--ref",
        reads.ref,
        "--gpu",
        "--model",
        str(model),
        "--threads",
        "2",
        "--region",
        "chr1:900-1100",
        "--outdir",
        str(out),
        "--reference-evidence",
        evidence,
    )
    assert _fast_vcf_calls(out / "s_snp.indel.clair3.vcf.gz") == reads.calls[:1]
    if evidence == "gvcf":
        assert (out / "s_snp.indel.clair3.g.vcf.gz").is_file()
        assert (out / "s_snp.indel.clair3.g.vcf.gz.tbi").is_file()
    (run,) = mps_clair3.caller.runs()
    # contract: MPS must retain CPU streaming/scaling, not CUDA's disk tensors.
    assert (run["opts"]["device"], run["opts"]["use_gpu"]) == ("mps", "False")
    assert run["model"] == str(model.resolve())


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("evidence", ["none", "gvcf"])
@pytest.mark.parametrize("sex", ["Male", "Female"])
@pytest.mark.parametrize("build", ["hg38", "hg19"])
def test_1106_mps_sex_partitions_handle_haploid_and_excluded_intervals(
    tmp_path, tmp_path_factory, mps_clair3, build, evidence, sex
):
    sample = _cached_sex_sample(
        tmp_path / "mps-sex",
        tmp_path_factory,
        ("chr20", "chrX", "chrY"),
        build,
    )
    run_wgsextract("sample", "set", "--input", str(sample.bam), "--sex", sex)
    model = make_model(tmp_path, "custom")
    out = tmp_path / "mps-sex-calls"
    result = api.call.small(
        api.CallSmallParams(
            caller="clair3",
            input=sample.bam,
            ref=sample.ref,
            outdir=out,
            model=str(model),
            gpu=True,
            threads=1,
            reference_evidence=evidence,
        )
    )
    assert result.status == "ok", result.error
    observed = {
        row[0]: row[-1] for row in _fast_vcf_calls(out / "s_snp.indel.clair3.vcf.gz")
    }
    assert observed == (
        {"chr20": "1/1", "chrX": "1", "chrY": "1"}
        if sex == "Male"
        else {"chr20": "1/1", "chrX": "1/1"}
    )
    if evidence == "gvcf":
        import gzip

        with gzip.open(
            out / "s_snp.indel.clair3.g.vcf.gz", "rt", encoding="utf-8"
        ) as source:
            contigs = {
                line.split("\t")[0] for line in source if not line.startswith("#")
            }
        assert contigs == set(observed)


@needs_tools("samtools", "bcftools", "tabix")
def test_1106_cuda_still_rejects_haploid_sex_partitions(sex_par, clair3_gpu):
    run_wgsextract("sample", "set", "--input", str(sex_par.bam), "--sex", "Male")
    result = api.call.small(
        api.CallSmallParams(
            caller="clair3",
            input=sex_par.bam,
            ref=sex_par.ref,
            outdir=sex_par.root / "cuda-calls",
            gpu=True,
            threads=1,
        ),
        check=False,
    )
    assert result.error is not None
    assert "does not support this sex/PAR ploidy policy" in result.error.message
    assert not clair3_gpu.clair3.runs()


@needs_tools("samtools", "bcftools", "tabix")
@pytest.mark.parametrize("choice", [None, "custom"])
def test_1106_mps_models_and_cram_version_ignore_cpu_launcher(
    tmp_path, tmp_path_factory, mps_clair3, monkeypatch, choice
):
    reads = _cached_dorado_sample(tmp_path, tmp_path_factory)
    selected_bin = tmp_path / "selected" / "bin"
    selected_bin.mkdir(parents=True)
    moved = selected_bin / "wgse-clair3"
    shutil.move(mps_clair3.tool, moved)
    monkeypatch.setenv("PATH", f"{selected_bin}{os.pathsep}{os.environ['PATH']}")
    model = make_model(selected_bin / "models", choice or "r1041_e82_400bps_sup_v500")
    actual = mps_clair3.tool.parent / "actual-caller"
    shutil.move(mps_clair3.tool.parent / "run_clair3.sh", actual)
    python_tool(
        selected_bin,
        "wgse-clair3",
        f"""
import os, sys
from pathlib import Path
if sys.argv[1:] == ["--wgse-device-check"]:
    print(Path({str(mps_clair3.state)!r}).read_text())
else:
    os.execv({str(actual)!r}, [{str(actual)!r}, *sys.argv[1:]])
""",
    )
    # A foreign CPU launcher is deliberately old. It must not force CRAM staging.
    python_tool(mps_clair3.tool.parent, "run_clair3.sh", 'print("Clair3 v2.0.4")')
    clear_tool_caches()
    result = api.call.small(
        api.CallSmallParams(
            caller="clair3",
            input=reads.cram,
            ref=reads.ref,
            model=choice,
            gpu=True,
            outdir=tmp_path / "selected-calls",
            threads=1,
        ),
        check=False,
    )
    if choice is None:
        assert result.error is not None
        assert str(model) in result.error.message
        assert "pinned SHA-256" in result.error.message
    else:
        assert result.status == "ok", result.error
        (run,) = mps_clair3.caller.runs()
        assert run["model"] == str(model.resolve())
        assert run["cram_version"] == [3, 1]
