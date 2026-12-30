"""Focused native aligners mem3 regressions."""

import json
import os
import shlex
import shutil
import sys
from argparse import Namespace
from pathlib import Path

import psutil
import pytest

from tests.alignment_test_helpers import _old_alignment
from tests.fake_tool_launchers import only_tools
from tests.fakes.fast_collate import install_fast_samtools_collate
from tests.fakes.pixi import fast_fake_pixi as fast_fake_pixi
from tests.test_alignment_commands import _samtools
from tests.test_native_aligners import (
    _GENOME_SIZED,
    GIB,
    _align,
    _bloat_0123,
    _capabilities,
    _env_bwa_mem3,
    _mapper,
    _mem3_needed,
    _mem3_reads,
    _mem3_realign_source,
    _native,
    _prepared_short_reads,
    _run_realign,
    sparse_truncate,
)
from tests.test_native_aligners import (
    _install_build as _base_install_build,
)
from tests.test_native_aligners import (
    _install_bwa_mem3 as _base_install_bwa_mem3,
)
from tests.test_native_aligners import (
    apple_silicon as apple_silicon,
)
from tests.test_native_aligners import (
    bwa_bin as bwa_bin,
)
from tests.test_native_aligners import (
    glibc_2_44 as glibc_2_44,
)
from tests.test_native_aligners import (
    linux as linux,
)
from tests.test_native_aligners import (
    linux_x86_64 as linux_x86_64,
)
from tests.test_native_aligners import (
    mem3_bin as mem3_bin,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import install_cached_build_parser
from wgsextract_cli.commands.alignment import preparation, short_reads
from wgsextract_cli.commands.realignment import resources as realign_resources
from wgsextract_cli.commands.realignment import steps as realign_steps
from wgsextract_cli.core import (
    native_aligners,
    progress,
    staged_alignment,
    utils,
    windows_arm64,
)
from wgsextract_cli.core.alignment.memory import (
    estimate_mapping_memory,
)
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import UsageError, WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _wrap_fast_probes(
    path: Path, *, capabilities: str, status: int = 0, version: str | None = None
) -> Path:
    """Answer ``capabilities`` / ``version`` directly in ``/bin/sh`` on POSIX.

    Spawning Python solely to print a fixed JSON capability document or version
    string costs ~35 ms per probe across dozens of tests; delegating alignment
    invocations to the original Python script keeps ``mem`` identical.
    """
    if os.name == "nt":
        return path
    first_line = path.read_bytes().splitlines()[:1]
    if not first_line or not (
        first_line[0] == f"#!{sys.executable}".encode()
        or (first_line[0].startswith(b"#!") and b"python" in first_line[0].lower())
    ):
        return path
    impl = path.with_name(f".{path.name}.impl.py")
    path.rename(impl)
    version_case = (
        f"  version) printf '%s\\n' {shlex.quote(version)}; exit 0 ;;\n"
        if version is not None
        else ""
    )
    script = (
        "#!/bin/sh\n"
        'case "$1" in\n'
        f"  capabilities) printf '%s' {shlex.quote(capabilities)}; exit {status} ;;\n"
        f"{version_case}"
        "esac\n"
        f'exec {shlex.quote(sys.executable)} {shlex.quote(str(impl))} "$@"\n'
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _install_bwa_mem3(
    bindir, name="wgse-bwa-mem3", capabilities=None, mem2="bwa-mem2", real_bin=None
):
    caps = capabilities or _capabilities("bwa-mem3")
    path = _base_install_bwa_mem3(
        bindir, name=name, capabilities=caps, mem2=mem2, real_bin=real_bin
    )
    version = "0.16.0-compact" if name == "wgse-bwa-mem3-compact" else "0.16.0"
    return _wrap_fast_probes(path, capabilities=caps, version=version)


def _install_build(bindir, engine, capabilities=None, status=0, real=None):
    caps = _capabilities(engine) if capabilities is None else capabilities
    path = _base_install_build(
        bindir, engine, capabilities=caps, status=status, real=real
    )
    return _wrap_fast_probes(path, capabilities=caps, status=status)


def _install_wgse_bwa_mem2(bindir, version):
    caps = _capabilities("bwa-mem2", version=version, metal_available=False)
    return _install_build(bindir, "bwa-mem2", capabilities=caps, real="bwa")


@pytest.mark.usefixtures("reference_memory_capacity")
@pytest.mark.parametrize("arch", ["AMD64", "ARM64"])
def test_windows_mem3_uses_installed_cpu_mapper(tmp_path, mem3_bin, monkeypatch, arch):
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(
        mem3_bin, capabilities=_capabilities("bwa-mem3", metal_available=False)
    )
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Windows", machine=lambda: arch),
    )
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: None)

    _, result = _align(reads, tmp_path / "mapped", "--aligner", "bwa-mem2")
    assert result.metrics["native_aligner"] == "wgse-bwa-mem3"
    assert result.metrics["native_aligner_backend"] == "cpu"
    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem2"


@pytest.mark.usefixtures("reference_memory_capacity")
def test_windows_mem3_without_avx2_falls_back_to_mem2(tmp_path, mem3_bin, monkeypatch):
    reads = _mem3_reads(tmp_path)
    for name in ("wgse-bwa-mem3", "wgse-bwa-mem3-compact"):
        _install_bwa_mem3(
            mem3_bin,
            name=name,
            capabilities=_capabilities("bwa-mem3", cpu_available=False),
        )
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: "Windows", machine=lambda: "AMD64"),
    )
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: None)

    _, result = _align(reads, tmp_path / "fallback", "--aligner", "bwa-mem2")
    assert result.metrics["aligner"] == "bwa-mem2"
    assert "native_aligner" not in result.metrics
    assert any("AVX2" in warning.message for warning in result.warnings)
    with pytest.raises(WGSExtractError, match="AVX2"):
        _align(reads, tmp_path / "explicit", "--aligner", "bwa-mem3")


@pytest.fixture(autouse=True)
def _fast_collate(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_samtools_collate(monkeypatch)
    # Heartbeat stall detection is tested in test_progress.py; skip per-poll
    # /proc tree scans in these aligner-selection regressions.
    monkeypatch.setattr(progress, "process_cpu_seconds", lambda *_pids: None)
    monkeypatch.setattr(utils, "process_cpu_seconds", lambda *_pids: None)
    install_cached_build_parser(monkeypatch)


@pytest.fixture(scope="module")
def _upstream_baselines(tmp_path_factory):
    """Build each upstream ``--native-aligners off`` baseline once per session."""
    root = tmp_path_factory.mktemp("mem3-aligner-baselines")
    base = tmp_path_factory.getbasetemp()
    shared = (
        base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    ) / "mem3-aligner-baselines-shared"
    cache: dict[str, Namespace] = {}

    def get(aligner: str) -> Namespace:
        if aligner in cache:
            return cache[aligner]
        shared.mkdir(parents=True, exist_ok=True)
        record_file = shared / f"{aligner}.json"
        lock_file = shared / f"{aligner}.lock"
        if record_file.is_file():
            data = json.loads(record_file.read_text(encoding="utf-8"))
            entry = Namespace(bam=data["bam"], records=data["records"])
            cache[aligner] = entry
            return entry
        with build_lock(str(lock_file)):
            if record_file.is_file():
                data = json.loads(record_file.read_text(encoding="utf-8"))
                entry = Namespace(bam=data["bam"], records=data["records"])
                cache[aligner] = entry
                return entry
            slot = root / aligner
            reads = _mem3_reads(slot)
            memory = psutil.virtual_memory()._replace(
                total=64 * GIB, available=64 * GIB
            )
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(psutil, "virtual_memory", lambda: memory)
                bam, _ = _align(
                    reads,
                    slot / "off",
                    "--aligner",
                    aligner,
                    "--native-aligners",
                    "off",
                )
            records = _samtools("view", bam)
            staged = record_file.with_suffix(f".{os.getpid()}.tmp")
            staged.write_text(
                json.dumps({"bam": bam, "records": records}), encoding="utf-8"
            )
            staged.replace(record_file)
            entry = Namespace(bam=bam, records=records)
            cache[aligner] = entry
            return entry

    return get


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize(
    ("aligner", "compat"), [("bwa", "bwa-mem"), ("bwa-mem2", "bwa-mem2")]
)
def test_wgse_bwa_mem3_stands_in_with_the_requested_aligners_records(
    tmp_path, mem3_bin, _upstream_baselines, aligner, compat
):
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin)

    native_bam, native = _align(reads, tmp_path / "auto", "--aligner", aligner)
    upstream = _upstream_baselines(aligner)

    # contract: --compat=<target> is what makes bwa-mem3 write the target's records.
    assert _mapper(native_bam, aligner).startswith(
        f"wgse-bwa-mem3 --backend auto mem --compat={compat} "
    )
    assert _samtools("view", native_bam) == upstream.records
    assert native.metrics["aligner"] == aligner
    assert native.metrics["bwa_mem3_mode"] == f"compat={compat}"
    assert _native(native) == {
        "native_aligner": "wgse-bwa-mem3",
        "native_aligner_version": "0.4.2",
        "native_aligner_source": "path",
        "native_aligner_backend": "metal",
    }
    assert native.provenance.tools["wgse-bwa-mem3"] == "0.4.2"
    assert not native.warnings


@pytest.mark.usefixtures("apple_silicon")
def test_without_bwa_mem2s_index_wgse_bwa_aligns_in_bwas_place(tmp_path, mem3_bin):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_bwa_mem3(mem3_bin)
    _install_build(mem3_bin, "bwa")

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa")

    assert _mapper(bam).startswith("wgse-bwa --backend auto mem ")
    assert result.metrics["native_aligner"] == "wgse-bwa"
    assert "bwa_mem3_mode" not in result.metrics


@pytest.mark.usefixtures("apple_silicon")
def test_a_mac_short_of_ram_for_bwa_mem3_aligns_with_bwa(tmp_path, mem3_bin, ram):
    # bwa-mem3's index takes about twice bwa's memory: on a Mac where only
    # bwa's pipeline fits, bwa aligns.
    reads = _mem3_reads(tmp_path, **_GENOME_SIZED)
    _install_bwa_mem3(mem3_bin)

    def needed(engine, gpu_bytes=0):
        return estimate_mapping_memory(
            reads.ref, engine, threads="2", memory="1G", samblaster=False,
            reads=2 * 140, read_length=100, gpu_bytes=gpu_bytes,
        ).total  # fmt: skip

    ram(2 * GIB + (needed("bwa") + needed("bwa-mem3", GIB // 4)) // 2)

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa")

    assert _mapper(bam).startswith("bwa mem ")
    assert _native(result) == {} and not result.warnings


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("aligner", ["bwa", "bwa-mem3"])
@pytest.mark.parametrize(
    ("available", "binary"), [(12, "wgse-bwa-mem3-compact"), (24, "wgse-bwa-mem3")]
)
def test_compact_only_when_stock_pipeline_does_not_fit(
    tmp_path, mem3_bin, ram, aligner, available, binary
):
    reads = _mem3_reads(tmp_path)
    sparse_truncate(Path(reads.ref + ".bwt.2bit.64"), 9 * GIB)
    _install_bwa_mem3(mem3_bin)
    _install_bwa_mem3(mem3_bin, name="wgse-bwa-mem3-compact")
    ram(16 * GIB if available == 12 else 32 * GIB, available=available * GIB)

    bam, result = _align(reads, tmp_path / "out", "--aligner", aligner)

    assert _mapper(bam).startswith(binary + " ")
    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem"
    assert result.metrics["native_aligner_backend"] == (
        "cpu" if available == 12 else "metal"
    )


@pytest.mark.usefixtures("apple_silicon")
def test_compact_refuses_when_sorting_would_exceed_ram(tmp_path, mem3_bin, ram):
    reads = _mem3_reads(tmp_path)
    sparse_truncate(Path(reads.ref + ".bwt.2bit.64"), 9 * GIB)
    _install_bwa_mem3(mem3_bin, name="wgse-bwa-mem3-compact")
    ram(16 * GIB, available=8 * GIB + GIB // 4)

    with pytest.raises(WGSExtractError, match="compact bwa-mem3.*including sorting"):
        _align(reads, tmp_path / "out", "--aligner", "bwa-mem3")


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("stock", [False, True])
def test_linux_auto_keeps_bwa_instead_of_compact(
    tmp_path, mem3_bin, fake_pixi, ram, stock
):
    reads = _mem3_reads(tmp_path)
    _bloat_0123(reads.ref)
    sparse_truncate(Path(reads.ref + ".bwt.2bit.64"), 9 * GIB)
    _install_bwa_mem3(mem3_bin, name="wgse-bwa-mem3-compact")
    ram(16 * GIB, available=10 * GIB)

    if stock:
        _env_bwa_mem3(fake_pixi, mem3_bin)
    compact, _ = _align(reads, tmp_path / "compact")
    plain, _ = _align(reads, tmp_path / "plain", "--native-aligners", "off")

    assert _mapper(compact).startswith("bwa mem ")
    assert _mapper(plain).startswith("bwa mem ")
    assert _samtools("view", compact) == _samtools("view", plain)


@pytest.fixture
def staging_bin(request, ram, monkeypatch):
    """Tools and RAM with which compact fits only if sorting waits for it: with
    a 9 GiB index, about 10.7 GiB together and 8.6 GiB in stages."""
    bindir = only_tools(request, "bwa", "bwa-mem2", "samtools", "samblaster")
    _install_bwa_mem3(bindir, name="wgse-bwa-mem3-compact")
    ram(16 * GIB, available=9 * GIB + GIB // 2)
    for module in (preparation, realign_resources):
        # Enough reads to fill the 1G per sort thread.
        monkeypatch.setattr(module, "regular_files_bytes", lambda _paths: 10 * GIB)
    return bindir


@pytest.fixture
def compact_reads(tmp_path, staging_bin):
    reads = _mem3_reads(tmp_path)
    _bloat_0123(reads.ref)
    sparse_truncate(Path(reads.ref + ".bwt.2bit.64"), 9 * GIB)
    return reads


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("aligner", ["bwa", "bwa-mem3"])
def test_compact_sorts_after_mapping_when_only_that_fits(
    tmp_path, compact_reads, aligner
):
    staged, result = _align(compact_reads, tmp_path / "staged", "--aligner", aligner)
    plain, _ = _align(compact_reads, tmp_path / "bwa", "--native-aligners", "off")

    assert _mapper(staged).startswith("wgse-bwa-mem3-compact mem --compat=bwa-mem ")
    assert result.metrics["alignment_mode"] == "staged_cpu"
    assert (
        result.metrics["native_aligner_backend_reason"]
        == "memory_budget_compact_staged"
    )
    assert _samtools("view", staged) == _samtools("view", plain)
    assert not list(tmp_path.rglob("*.staged-*/*.bam"))


@pytest.mark.usefixtures("linux")
@pytest.mark.parametrize("wgse_bwa_installed", [False, True])
def test_saved_compact_mapping_resumes_when_more_ram_is_free(
    tmp_path, compact_reads, staging_bin, ram, monkeypatch, wgse_bwa_installed
):
    real_pipeline = staged_alignment.run_pipeline
    steps = []

    def pipeline(stages, *, description, **options):
        steps.append(description)
        if len(steps) == 2:
            raise WGSExtractError("interrupted")
        return real_pipeline(stages, description=description, **options)

    monkeypatch.setattr(staged_alignment, "run_pipeline", pipeline)
    # Create a checkpoint with the earlier Linux automatic compact policy.
    with monkeypatch.context() as legacy:
        legacy.setattr(short_reads, "on_linux", lambda: False)
        with pytest.raises(WGSExtractError, match="interrupted"):
            _align(compact_reads, tmp_path / "out")
    ram(64 * GIB)
    if wgse_bwa_installed:
        # Installing wgse-bwa must not discard a saved compact MEM3 mapping.
        _install_build(
            staging_bin,
            "bwa",
            _capabilities("bwa", metal_available=False, metal_hardware_supported=False),
        )

    bam, result = _align(compact_reads, tmp_path / "out")

    assert steps == [
        "Staged CPU alignment",
        "Staged duplicate marking/sorting",
        "Staged duplicate marking/sorting",
        "Staged merge",
    ]
    assert result.metrics["alignment_mode"] == "staged_cpu"
    plain, _ = _align(compact_reads, tmp_path / "bwa", "--native-aligners", "off")
    assert _samtools("view", bam) == _samtools("view", plain)


@pytest.mark.usefixtures("linux_x86_64")
def test_staged_compact_short_of_disk_leaves_bwa_running(
    tmp_path, compact_reads, monkeypatch
):
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: usage._replace(free=GIB))

    bam, result = _align(compact_reads, tmp_path / "out")

    assert _mapper(bam).startswith("bwa mem ")
    assert "alignment_mode" not in result.metrics


@pytest.mark.usefixtures("apple_silicon")
def test_staged_compact_does_not_replace_a_metal_plan(
    tmp_path, compact_reads, staging_bin
):
    _install_build(staging_bin, "bwa")

    bam, _ = _align(compact_reads, tmp_path / "out")

    assert _mapper(bam).startswith("wgse-bwa ")


@pytest.mark.usefixtures("linux_x86_64", "staging_bin")
def test_realign_extracts_fastqs_for_staged_compact(tmp_path):
    source, ref = _mem3_realign_source(tmp_path)
    sparse_truncate(Path(ref + ".bwt.2bit.64"), 9 * GIB)
    out = tmp_path / "out"

    result = _run_realign(source, ref, out, aligner="bwa-mem3", memory="1G")

    assert " -p " not in _mapper(str(out / "x_aligned.bam"))
    assert result.metrics["alignment_mode"] == "staged_cpu"
    assert not list(tmp_path.rglob("*.fastq.gz"))


@pytest.mark.usefixtures("apple_silicon")
def test_an_unusable_wgse_bwa_mem3_warns_and_bwa_aligns(tmp_path, mem3_bin):
    reads = _mem3_reads(tmp_path)
    build = _install_bwa_mem3(
        mem3_bin, capabilities=_capabilities("bwa-mem3", version="0.1.0")
    )

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa")

    assert _mapper(bam).startswith("bwa mem ")
    (warning,) = result.warnings
    assert warning.code == "native_aligner_unusable"
    assert warning.details == {
        "binary": "wgse-bwa-mem3",
        "path": str(build),
        "aligner": "bwa",
    }


@pytest.mark.usefixtures("apple_silicon")
def test_aligner_bwa_mem3_writes_bwas_records(tmp_path, mem3_bin, _upstream_baselines):
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin)

    bam, result = _align(reads, tmp_path / "mem3", "--aligner", "bwa-mem3")
    bwa = _upstream_baselines("bwa")

    # contract: bwa-mem3 stands for bwa's exact records unless --fast.
    assert _mapper(bam).startswith("wgse-bwa-mem3 --backend auto mem --compat=bwa-mem ")
    assert _samtools("view", bam) == bwa.records
    assert result.metrics["aligner"] == "bwa-mem3"
    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem"
    assert not result.warnings


@pytest.mark.parametrize(
    ("machine", "options"),
    [(("Linux", "aarch64"), ()), (("Darwin", "arm64"), ("--native-aligners", "off"))],
)
def test_fast_aligns_with_bwa_mem3s_preset_and_warns(
    tmp_path, mem3_bin, monkeypatch, ram, machine, options
):
    # Where wgse-bwa-mem3 isn't built (Linux ARM64), or with native aligners
    # off, bwa-mem3 from PATH runs even with wgse-bwa-mem3 installed.
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin)
    _install_bwa_mem3(mem3_bin, name="bwa-mem3")
    system, arch = machine
    monkeypatch.setattr(
        native_aligners,
        "platform",
        Namespace(system=lambda: system, machine=lambda: arch),
    )
    ram(64 * GIB)

    bam, result = _align(reads, tmp_path / "out", "--fast", *options)

    # contract: --fast is the opt-in that trades BWA's alignments for speed.
    assert _mapper(bam).startswith("bwa-mem3 mem --fast ")
    assert result.metrics["aligner"] == "bwa-mem3"
    assert result.metrics["bwa_mem3_mode"] == "fast"
    assert _native(result) == {}
    assert result.provenance.tools["bwa-mem3"] == "0.16.0"
    assert [w.code for w in result.warnings] == ["bwa_mem3_fast"]


@pytest.mark.parametrize(
    "options",
    [
        ("--aligner", "bwa", "--fast"),
        ("--aligner", "minimap2", "--fast"),
        ("--long-read", "--fast"),
        ("--gpu", "--fast"),
        ("--platform", "ultima", "--fast"),
    ],
)
def test_fast_is_refused_for_other_aligners(tmp_path, options):
    reads = _prepared_short_reads(tmp_path)

    with pytest.raises(UsageError, match="--fast"):
        _align(reads, tmp_path / "out", *options)


@pytest.mark.parametrize(
    ("options", "advice"),
    [
        (("--aligner", "bwa-mem3"), "Or align with --aligner auto."),
        (("--fast",), "Or drop --fast."),
        (("--aligner", "bwa-mem3", "--fast"), "--aligner auto without --fast."),
    ],
)
def test_bwa_mem3_without_bwa_mem3_fails_clearly(tmp_path, mem3_bin, options, advice):
    reads = _mem3_reads(tmp_path)

    with pytest.raises(WGSExtractError) as raised:
        _align(reads, tmp_path / "out", *options)

    message = str(raised.value)
    assert "needs wgse-bwa-mem3" in message
    assert "or bwa-mem3 (Bioconda" in message
    assert message.endswith(advice)


@pytest.mark.usefixtures("apple_silicon")
def test_native_aligners_off_names_the_installed_wgse_bwa_mem3(tmp_path, mem3_bin):
    # #590 review: the error told the user to install what they already had.
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin)

    with pytest.raises(WGSExtractError, match="native_aligners is off"):
        _align(reads, tmp_path / "out", "--fast", "--native-aligners", "off")


@pytest.mark.usefixtures("apple_silicon")
def test_aligner_bwa_mem3_without_bwa_mem2s_index_fails_clearly(tmp_path, mem3_bin):
    reads = _prepared_short_reads(tmp_path, index_bwa=True)
    _install_bwa_mem3(mem3_bin)

    with pytest.raises(UsageError, match="ref index --aligner bwa-mem2"):
        _align(reads, tmp_path / "out", "--aligner", "bwa-mem3")


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("collate_gib", [1, 6])
def test_realign_plans_compact_before_deciding_to_stream(
    tmp_path, mem3_bin, ram, monkeypatch, collate_gib
):
    source, ref = _mem3_realign_source(tmp_path)
    sparse_truncate(Path(ref + ".bwt.2bit.64"), 11 * GIB)
    _install_bwa_mem3(mem3_bin)
    _install_bwa_mem3(mem3_bin, name="wgse-bwa-mem3-compact")
    ram(16 * GIB, available=14 * GIB)
    monkeypatch.setattr(realign_steps, "indexed_read_count", lambda *_: 10_000_000)
    monkeypatch.setattr(
        realign_steps, "collate_working_memory", lambda *a, **kw: collate_gib * GIB
    )
    out = tmp_path / "out"

    result = _run_realign(source, ref, out, aligner="bwa-mem3")

    mapper = _mapper(str(out / "x_aligned.bam"))
    assert result.metrics["native_aligner"] == "wgse-bwa-mem3-compact"
    assert (" -p " in mapper) == (collate_gib == 1)


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize(
    ("available", "message"),
    [(8, "Even compact bwa-mem3"), (24, "Stock bwa-mem3 fits")],
)
def test_realign_rejects_compact_only_install_before_extraction(
    tmp_path, mem3_bin, ram, available, message
):
    source, ref = _mem3_realign_source(tmp_path)
    sparse_truncate(Path(ref + ".bwt.2bit.64"), 10 * GIB)
    _install_bwa_mem3(mem3_bin, name="wgse-bwa-mem3-compact")
    ram(32 * GIB, available=available * GIB)
    out = tmp_path / "out"

    with pytest.raises(WGSExtractError, match=message):
        _run_realign(source, ref, out, aligner="bwa-mem3", keep_fastq=True)

    assert not list(out.rglob("*.fastq.gz"))


@pytest.mark.usefixtures("apple_silicon")
def test_realign_fast_streams_into_bwa_mem3_and_a_resumed_run_still_warns(
    tmp_path, mem3_bin
):
    source, ref = _mem3_realign_source(tmp_path)
    _install_bwa_mem3(mem3_bin)
    outdir = tmp_path / "out"

    first = _run_realign(source, ref, outdir, fast=True)
    bam = outdir / "x_aligned.bam"
    written = bam.stat().st_mtime_ns
    resumed = _run_realign(source, ref, outdir, fast=True)

    assert _mapper(str(bam)).startswith("wgse-bwa-mem3 --backend auto mem --fast ")
    assert " -p " in _mapper(str(bam))
    assert bam.stat().st_mtime_ns == written
    for result in (first, resumed):
        assert result.metrics["bwa_mem3_mode"] == "fast"
        assert result.metrics["native_aligner"] == "wgse-bwa-mem3"
        assert [w.code for w in result.warnings] == ["bwa_mem3_fast"]


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("aligner", ["bwa", "auto"])
def test_bwa_aligns_when_only_its_pipeline_fits_the_ram_available(
    tmp_path, mem3_bin, ram, aligner
):
    # #590 review: the stand-in for bwa was checked against total RAM, so with
    # too little available it took bwa's place (and auto, having dropped
    # bwa-mem2 for low available RAM, picked the bigger stand-in). A sparse
    # .0123 makes bwa-mem2's index hs38-sized next to bwa-mem3's.
    reads = _mem3_reads(tmp_path, **_GENOME_SIZED)
    _bloat_0123(reads.ref)
    _install_bwa_mem3(mem3_bin)
    bwa = _mem3_needed(reads, "bwa")
    stand_in = _mem3_needed(reads, "bwa-mem3", gpu_bytes=GIB // 4)
    ram(64 * GIB, available=(bwa + stand_in) // 2)

    bam, result = _align(reads, tmp_path / "out", "--aligner", aligner)

    assert _mapper(bam).startswith("bwa mem ")
    assert "bwa_mem3_mode" not in result.metrics


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("command", ["align", "realign"])
def test_explicit_bwa_mem2_still_stops_when_its_stand_in_does_not_fit(
    tmp_path, mem3_bin, ram, command
):
    # #590 review: with wgse-bwa-mem3 standing in, --aligner bwa-mem2 lost its
    # hard memory check in align (realign still stopped).
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin)
    ram(64 * GIB, available=GIB)
    outdir = tmp_path / "out"

    with pytest.raises(WGSExtractError) as raised:
        if command == "align":
            _align(reads, outdir, "--aligner", "bwa-mem2")
        else:
            (tmp_path / "old").mkdir()
            source, _ = _old_alignment(tmp_path, reads.genome[:6_000])
            _run_realign(source, reads.ref, outdir, aligner="bwa-mem2")

    message = str(raised.value)
    assert "wgse-bwa-mem3 (in place of bwa-mem2) alignment is estimated" in message
    assert "Use --aligner bwa" in message
    assert not list(outdir.glob("*.bam")) and not list(outdir.glob("*.fastq.gz"))


@pytest.mark.usefixtures("apple_silicon")
def test_the_stand_in_takes_bwa_mem2s_place_when_it_needs_less(tmp_path, mem3_bin, ram):
    # A reference whose bwa-mem2 index (.0123) is far bigger than bwa-mem3
    # needs, as hs38's is: on a Mac whose RAM less headroom is below the
    # stand-in's estimate, the stand-in still beats bwa-mem2. The .0123 is
    # sparse, so the fake writes bwa-mem2's records with bwa.
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin, mem2="bwa")
    _bloat_0123(reads.ref)
    stand_in = _mem3_needed(reads, "bwa-mem3", memory="256M", gpu_bytes=GIB // 4)
    ram(stand_in + GIB)

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa-mem2")

    assert _mapper(bam, "bwa").startswith(
        "wgse-bwa-mem3 --backend auto mem --compat=bwa-mem2 "
    )
    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem2"


@pytest.mark.usefixtures("apple_silicon")
def test_realign_streams_into_the_stand_in_with_bwa_mem2s_records(tmp_path, mem3_bin):
    source, ref = _mem3_realign_source(tmp_path)
    _install_bwa_mem3(mem3_bin)

    result = _run_realign(source, ref, tmp_path / "out")
    _run_realign(source, ref, tmp_path / "off", native_aligners="off")

    bam = str(tmp_path / "out" / "x_aligned.bam")
    assert _mapper(bam, "bwa-mem2").startswith(
        "wgse-bwa-mem3 --backend auto mem --compat=bwa-mem2 "
    )
    assert " -p " in _mapper(bam, "bwa-mem2")
    steps = json.loads(
        (tmp_path / "out" / "x_aligned.bam.steps.json").read_text(encoding="utf-8")
    )
    assert "extract" not in steps["steps"]
    assert _samtools("view", bam) == _samtools(
        "view", str(tmp_path / "off" / "x_aligned.bam")
    )
    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem2"


@pytest.mark.usefixtures("apple_silicon")
def test_realign_bwa_mem2_with_the_stand_in_needs_no_0123_file(tmp_path, mem3_bin):
    # #590 review: the stand-in maps without bwa-mem2's .0123 file, so realign
    # neither requires nor builds it (it refused before extraction when the
    # build wouldn't fit the RAM).
    source, ref = _mem3_realign_source(tmp_path)
    Path(ref + ".0123").unlink()
    _install_bwa_mem3(mem3_bin, mem2="bwa")

    result = _run_realign(source, ref, tmp_path / "out", aligner="bwa-mem2")

    assert result.metrics["bwa_mem3_mode"] == "compat=bwa-mem2"
    assert (tmp_path / "out" / "x_aligned.bam").is_file()
    assert not Path(ref + ".0123").exists()


@pytest.mark.usefixtures("apple_silicon")
def test_realign_bwa_mem3_warns_once_about_an_unusable_build(tmp_path, mem3_bin):
    # #590 review: the check before extraction and the alignment each warned.
    source, ref = _mem3_realign_source(tmp_path)
    _install_bwa_mem3(mem3_bin, capabilities=_capabilities("bwa-mem3", version="0.1.0"))
    _install_bwa_mem3(mem3_bin, name="bwa-mem3")

    result = _run_realign(source, ref, tmp_path / "out", aligner="bwa-mem3")

    bam = str(tmp_path / "out" / "x_aligned.bam")
    assert _mapper(bam, "bwa").startswith("bwa-mem3 mem --compat=bwa-mem ")
    assert [w.code for w in result.warnings] == ["native_aligner_unusable"]


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("command", ["align", "realign"])
@pytest.mark.parametrize(("version", "fits"), [("0.5.0", True), ("0.4.1", False)])
def test_wgse_bwa_mem2_from_0_5_0_is_not_budgeted_its_0123_file(
    tmp_path, mem3_bin, ram, caplog, command, version, fits
):
    # #595: wgse-bwa-mem2 0.5.0 maps without the .0123 file, but --aligner
    # bwa-mem2's memory gate counted it (6.2 GB for hs38) and refused to run.
    if command == "align":
        reads = _mem3_reads(tmp_path)
        ref = reads.ref
    else:
        source, ref = _mem3_realign_source(tmp_path)
        reads = Namespace(ref=ref)
    _bloat_0123(ref)
    _install_wgse_bwa_mem2(mem3_bin, version)
    without_0123 = _mem3_needed(reads, "wgse-bwa-mem2", memory="256M")
    ram(64 * GIB, available=without_0123 + 2 * GIB)
    outdir = tmp_path / "out"
    caplog.set_level("INFO")

    def run():
        if command == "align":
            return _align(reads, outdir, "--aligner", "bwa-mem2")[1]
        return _run_realign(source, ref, outdir, aligner="bwa-mem2")

    if not fits:
        with pytest.raises(WGSExtractError, match="bwa-mem2 alignment is estimated"):
            run()
        assert not list(outdir.glob("*.bam"))
        return
    result = run()

    assert result.metrics["native_aligner"] == "wgse-bwa-mem2"
    assert result.metrics["native_aligner_version"] == "0.5.0"
    assert "wgse-bwa-mem2 alignment memory estimate" in caplog.text


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("command", ["align", "realign"])
def test_wgse_bwa_mem2_from_0_5_0_needs_no_0123_file(tmp_path, mem3_bin, command):
    # #595: neither wgse-bwa-mem2 0.5.0 backend reads the .0123 file, so it
    # is neither required nor built.
    if command == "align":
        reads = _mem3_reads(tmp_path)
        ref = reads.ref
    else:
        source, ref = _mem3_realign_source(tmp_path)
    Path(ref + ".0123").unlink()
    _install_wgse_bwa_mem2(mem3_bin, "0.5.0")
    outdir = tmp_path / "out"

    if command == "align":
        _, result = _align(reads, outdir, "--aligner", "bwa-mem2")
    else:
        result = _run_realign(source, ref, outdir, aligner="bwa-mem2")

    assert result.metrics["native_aligner"] == "wgse-bwa-mem2"
    assert list(outdir.glob("*_aligned.bam"))
    assert not Path(ref + ".0123").exists()


@pytest.mark.usefixtures("apple_silicon")
def test_wgse_bwa_mem2_0_5_0_aligns_when_the_stand_in_needs_more(
    tmp_path, mem3_bin, ram
):
    # #595: the stand-in was compared with bwa-mem2's estimate including the
    # .0123 file, so it took the place of a wgse-bwa-mem2 that needs less.
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin, mem2="bwa")
    _install_wgse_bwa_mem2(mem3_bin, "0.5.0")
    _bloat_0123(reads.ref)
    stand_in = _mem3_needed(reads, "bwa-mem3", memory="256M", gpu_bytes=GIB // 4)
    assert _mem3_needed(reads, "wgse-bwa-mem2", memory="256M") < stand_in - GIB
    ram(stand_in + GIB)

    bam, result = _align(reads, tmp_path / "out", "--aligner", "bwa-mem2")

    assert _mapper(bam, "bwa").startswith("wgse-bwa-mem2 mem ")
    assert "bwa_mem3_mode" not in result.metrics


@pytest.mark.usefixtures("apple_silicon")
def test_native_aligners_off_still_budgets_bwa_mem2s_0123_file(tmp_path, mem3_bin, ram):
    # #658 review: with wgse-bwa-mem2 0.5.0 installed but turned off, upstream
    # bwa-mem2 runs, which loads the .0123 file, so the gate still counts it.
    reads = _mem3_reads(tmp_path)
    _bloat_0123(reads.ref)
    _install_wgse_bwa_mem2(mem3_bin, "0.5.0")
    without_0123 = _mem3_needed(reads, "wgse-bwa-mem2", memory="256M")
    ram(64 * GIB, available=without_0123 + 2 * GIB)

    with pytest.raises(WGSExtractError, match="bwa-mem2 alignment is estimated"):
        _align(
            reads, tmp_path / "out", "--aligner", "bwa-mem2",
            "--native-aligners", "off",
        )  # fmt: skip


@pytest.mark.usefixtures("apple_silicon")
def test_native_aligners_off_still_needs_bwa_mem2s_0123_file(tmp_path, mem3_bin):
    # #658 review: upstream bwa-mem2 reads the .0123 file, so with the
    # installed wgse-bwa-mem2 0.5.0 turned off align builds it first.
    reads = _mem3_reads(tmp_path)
    Path(reads.ref + ".0123").unlink(missing_ok=True)
    _install_wgse_bwa_mem2(mem3_bin, "0.5.0")

    bam, result = _align(
        reads, tmp_path / "out", "--aligner", "bwa-mem2", "--native-aligners", "off"
    )

    assert _mapper(bam, "bwa-mem2").startswith("bwa-mem2 mem ")
    assert "native_aligner" not in result.metrics
    assert Path(reads.ref + ".0123").is_file()


def _mem3_version(version):
    return _capabilities("bwa-mem3", version=version)


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize(
    ("mem3", "mem2", "native"),
    [
        ("0.4.1", "0.5.5", "wgse-bwa-mem2"),
        ("0.4.1", None, None),
        ("0.4.2", "0.5.4", "wgse-bwa-mem3"),
    ],
)
def test_3067_only_a_fixed_bwa_mem3_stands_in_for_bwa_mem2(
    tmp_path, mem3_bin, mem3, mem2, native
):
    # bwa-mem3 before 0.4.2 misplaces reads at the reference start in
    # bwa-mem2's records, but took a fixed bwa-mem2's place.
    reads = _mem3_reads(tmp_path)
    _install_bwa_mem3(mem3_bin, capabilities=_mem3_version(mem3))
    if mem2:
        _install_wgse_bwa_mem2(mem3_bin, mem2)

    _, result = _align(reads, tmp_path / "mem2", "--aligner", "bwa-mem2")
    assert result.metrics["aligner"] == "bwa-mem2"
    assert result.metrics.get("native_aligner") == native

    if mem3 == "0.4.1" and mem2 == "0.5.5":
        # bwa's records don't have the fault, so any supported build writes them.
        _, result = _align(reads, tmp_path / "bwa", "--aligner", "bwa")
        assert result.metrics["native_aligner"] == "wgse-bwa-mem3"


def _steps_run(result):
    return {s["step"] for s in result.details["steps"] if s["action"] == "run"}


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("command", ["align", "realign"])
@pytest.mark.parametrize("aligner", ["bwa-mem2", "auto"])
@pytest.mark.parametrize("fixed", ["wgse-bwa-mem2", "wgse-bwa-mem3"])
def test_3067_a_fixed_build_reruns_an_affected_alignment(
    tmp_path, mem3_bin, command, aligner, fixed
):
    # The journal recorded only upstream bwa-mem2's version, so an alignment
    # with misplaced reads was reused after the fixed build was installed.
    if command == "align":
        reads = _mem3_reads(tmp_path)
        run = lambda: _align(reads, tmp_path / "out", "--aligner", aligner)[1]  # noqa: E731
    else:
        source, ref = _mem3_realign_source(tmp_path)
        run = lambda: _run_realign(source, ref, tmp_path / "out", aligner=aligner)  # noqa: E731
    _install_wgse_bwa_mem2(mem3_bin, "0.5.4")

    assert run().metrics["native_aligner_version"] == "0.5.4"
    assert "align" not in _steps_run(run())

    if fixed == "wgse-bwa-mem2":
        _install_wgse_bwa_mem2(mem3_bin, "0.5.5")
    else:
        _install_bwa_mem3(mem3_bin)
    rerun = run()
    assert "align" in _steps_run(rerun)
    assert rerun.metrics["native_aligner"] == fixed
    assert "align" not in _steps_run(run())

    # The other fixed build doesn't invalidate a fixed alignment.
    _install_wgse_bwa_mem2(mem3_bin, "0.5.5")
    _install_bwa_mem3(mem3_bin)
    assert "align" not in _steps_run(run())


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("aligner", ["bwa", "auto"])
def test_3067_fixed_builds_keep_an_alignment_with_bwas_records(
    tmp_path, mem3_bin, aligner
):
    reads = _mem3_reads(tmp_path)
    # Without bwa-mem2's .0123 file auto keeps bwa's records.
    Path(reads.ref + ".0123").unlink()
    run = lambda: _align(reads, tmp_path / "out", "--aligner", aligner)[1]  # noqa: E731
    assert run().metrics["aligner"] == "bwa"

    _install_wgse_bwa_mem2(mem3_bin, "0.5.5")
    _install_bwa_mem3(mem3_bin)

    assert not _steps_run(run())


@pytest.mark.parametrize(
    ("build", "fixed"),
    [
        ("wgse_3", False),
        ("wgse_4", True),
        ("wgse_arm64_0", False),
        ("wgse_arm64_2", True),
    ],
)
def test_3067_windows_bwa_mem2_packages_are_told_apart_by_build(
    tmp_path, monkeypatch, build, fixed
):
    # Both report version 2.3, so the version alone reused affected alignments.
    from wgsextract_cli.core import dependencies

    exe = tmp_path / "Library/bin/bwa-mem2.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    (tmp_path / "conda-meta").mkdir()
    (tmp_path / "conda-meta" / f"bwa-mem2-2.3-{build}.json").write_text(
        json.dumps(
            {"name": "bwa-mem2", "build": build, "files": ["Library/bin/bwa-mem2.exe"]}
        ),
        encoding="utf-8",
    )
    # Windows' shutil.which spells the suffix as PATHEXT does.
    found = exe.with_suffix(".EXE") if os.name == "nt" else exe
    monkeypatch.setattr(dependencies, "get_tool_path", lambda tool: str(found))

    command = native_aligners.AlignerCommand("bwa-mem2")
    assert command.fixes_mem2_start is fixed
    assert not native_aligners.AlignerCommand("bwa").fixes_mem2_start


@pytest.mark.usefixtures("apple_silicon")
@pytest.mark.parametrize("command", ["align", "realign"])
@pytest.mark.parametrize("fixed_first", [False, True])
def test_3067_resume_goes_by_the_build_that_ran(
    tmp_path, mem3_bin, ram, command, fixed_first
):
    # With only bwa-mem3 fixed, low memory makes bwa-mem2 align. The journal
    # recorded what was installed, so that alignment was reused once bwa-mem3 fit.
    if command == "align":
        reads = _mem3_reads(tmp_path)
        run = lambda: _align(reads, tmp_path / "out", "--aligner", "bwa-mem2")[1]  # noqa: E731
    else:
        source, ref = _mem3_realign_source(tmp_path)
        reads = Namespace(ref=ref)
        run = lambda: _run_realign(source, ref, tmp_path / "out", aligner="bwa-mem2")  # noqa: E731
    _bloat_0123(reads.ref)
    _install_bwa_mem3(mem3_bin, mem2="bwa")
    _install_wgse_bwa_mem2(mem3_bin, "0.5.4")
    low = _mem3_needed(reads, "bwa-mem3", memory="256M", gpu_bytes=GIB // 4) + GIB

    ram(64 * GIB if fixed_first else low)
    first = run()
    assert first.metrics["native_aligner"] == (
        "wgse-bwa-mem3" if fixed_first else "wgse-bwa-mem2"
    )

    # While bwa-mem3 doesn't fit, a rerun could do no better.
    ram(low)
    resumed = run()
    assert "align" not in _steps_run(resumed)

    ram(64 * GIB)
    again = run()
    assert ("align" in _steps_run(again)) is not fixed_first
    assert again.metrics["native_aligner"] == "wgse-bwa-mem3"
    if not fixed_first:
        assert "align" not in _steps_run(run())
    ran = [r.metrics["bwa_mem2_reference_start_fixed"] for r in (first, resumed, again)]
    assert ran == [fixed_first, fixed_first, True]
