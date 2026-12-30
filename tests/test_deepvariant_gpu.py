"""Focused deepvariant gpu regressions."""

import json
import os
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.disk_volumes import GIB
from tests.fake_tool_launchers import expose_tool_fakes, require_bare_name_fakes
from tests.fakes.deepvariant import FakeDeepVariant
from tests.fakes.docker import FakeDocker
from tests.fakes.gpu import set_gpus
from tests.fakes.in_process_dv import enable_in_process_dv, uses_in_process_dv
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    require_runnable,
    snp_sample,
    vcf_calls,
)
from tests.test_deepvariant import (
    CORE_TOOLS,
    CPU_DIGEST,
    CPU_ID,
    OTHER_DIGEST,
    STAGES,
    ULTIMA,
    as_pre601_journal,
    as_v085_journal,
    batch_warned,
    configure_ultima_gpu,
    dv_flags,
    gpu_stages,
    pinned_ultima_gpu,
    recorded_images,
    recorded_params,
    stage_runs,
    ultima_gpu_run,
    without_gpu_driver,
)
from tests.test_deepvariant import (
    apple as apple,
)
from tests.test_deepvariant import (
    arm64 as arm64,
)
from tests.test_deepvariant import (
    big_cram as big_cram,
)
from tests.test_deepvariant import (
    genome_fai as genome_fai,
)
from tests.test_deepvariant import (
    linux_native as linux_native,
)
from tests.test_deepvariant import (
    linux_x86 as linux_x86,
)
from tests.test_deepvariant import (
    mac_native as mac_native,
)
from tests.test_deepvariant import (
    rosetta as rosetta,
)
from tests.test_host_requirement_memory import memory_probes
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from wgsextract_cli import api
from wgsextract_cli.api import _platform_support
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.commands.call.deepvariant_pipeline import models as dv_models
from wgsextract_cli.core import containers
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
)

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@pytest.fixture(scope="module")
def _default_sample(tmp_path_factory: pytest.TempPathFactory):
    require_runnable("samtools", "bcftools", "tabix")
    return snp_sample(tmp_path_factory.mktemp("dv-default-reads"))


@pytest.fixture(scope="module")
def _ultima_sample(tmp_path_factory: pytest.TempPathFactory):
    require_runnable("samtools", "bcftools", "tabix")
    return snp_sample(
        tmp_path_factory.mktemp("dv-ultima-reads"), ULTIMA[0], tags=ULTIMA[1]
    )


def _clone_run_out(src_out: Path, dest_out: Path) -> None:
    """Copy a module-scoped DeepVariant output directory into a test's outdir."""
    shutil.copytree(src_out, dest_out, copy_function=shutil.copy2)
    src_json = json.dumps(str(src_out))[1:-1]
    dest_json = json.dumps(str(dest_out))[1:-1]
    for path in (
        dest_out / "deepvariant.vcf.gz.steps.json",
        *dest_out.glob("manifests/*.manifest.json"),
    ):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            if src_json in text:
                path.write_text(text.replace(src_json, dest_json), encoding="utf-8")


def _mock_64gib_ram(mp: pytest.MonkeyPatch) -> None:
    mp.setattr(alignment_memory, "total_memory", lambda: 64 * GIB)
    mp.setattr(alignment_memory, "available_memory", lambda: 64 * GIB)


@pytest.fixture(scope="module")
def _pinned_ultima_out(
    tmp_path_factory: pytest.TempPathFactory, _default_sample, _ultima_sample
) -> Path:
    """One completed pinned ULTIMA GPU run reused read-only by #597 tests."""
    root = tmp_path_factory.mktemp("dv-pinned-ultima")
    out = root / "out"
    with pytest.MonkeyPatch.context() as mp:
        require_bare_name_fakes()
        mp.setattr("sys.platform", "linux")
        mp.setattr("platform.machine", lambda: "x86_64")
        _mock_64gib_ram(mp)
        mp.setattr(containers, "OOM_EVENT_GRACE", 0)
        fake = FakeDeepVariant(
            root / "deepvariant", CORE_TOOLS["samtools"], CORE_TOOLS["bcftools"]
        )
        docker = FakeDocker(root / "docker" / "bin", fake.bin)
        docker.add_image(deepvariant.DEFAULT_IMAGE)
        gpus = root / "gpus.json"
        configure_ultima_gpu(docker, gpus)
        mp.setenv(
            "PATH", f"{docker.root.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
        )
        enable_in_process_dv(mp, docker, fake, gpus=gpus)
        install_fast_htslib_queries(mp)
        clear_tool_caches()
        install_tool_version_cache(mp)
        env = SimpleNamespace(
            sample=_default_sample,
            ultima=_ultima_sample,
            deepvariant=fake,
            docker=docker,
            gpus=gpus,
            out=out,
            tmp=root,
        )
        pinned_ultima_gpu(env)
        gpu_call(env)
    return out


@pytest.fixture(scope="module")
def _cpu_pinned_out(tmp_path_factory: pytest.TempPathFactory, _default_sample) -> Path:
    """One completed CPU digest-pinned run reused read-only by #601 tests."""
    root = tmp_path_factory.mktemp("dv-cpu-pinned")
    out = root / "out"
    with pytest.MonkeyPatch.context() as mp:
        require_bare_name_fakes()
        mp.setattr("sys.platform", "linux")
        mp.setattr("platform.machine", lambda: "x86_64")
        _mock_64gib_ram(mp)
        mp.setattr(containers, "OOM_EVENT_GRACE", 0)
        fake = FakeDeepVariant(
            root / "deepvariant", CORE_TOOLS["samtools"], CORE_TOOLS["bcftools"]
        )
        docker = FakeDocker(root / "docker" / "bin", fake.bin)
        docker.add_image(
            deepvariant.DEFAULT_IMAGE, image_id=CPU_ID, repo_digests=(CPU_DIGEST,)
        )
        mp.setenv(
            "PATH", f"{docker.root.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
        )
        enable_in_process_dv(mp, docker, fake)
        install_fast_htslib_queries(mp)
        clear_tool_caches()
        install_tool_version_cache(mp)
        env = SimpleNamespace(
            sample=_default_sample,
            deepvariant=fake,
            docker=docker,
            out=out,
            tmp=root,
        )
        call(env)
    return out


def call(dv, *options, reads=None, out=None, threads="4"):
    fast_run_wgsextract(
        "call", "small", "--caller", "deepvariant", "--input", str(reads or dv.sample.bam),
        "--ref", dv.sample.ref, "--outdir", str(out or dv.out), "--threads", threads,
        *options,
    )  # fmt: skip


def gpu_call(dv, *options):
    call(dv, "--gpu", *options, reads=dv.ultima.bam)


def rerun(dv, *options, **kwargs):
    """Forget earlier runs, stop failing and call again."""
    dv.deepvariant.fail(None)
    dv.deepvariant.clear()
    dv.docker.clear()
    call(dv, *options, **kwargs)


def resume_v085(dv, image_id, *options, seed_out: Path | None = None):
    """Run (or clone a seeded run), turn the journal into v0.8.5's, and run again."""
    digest = pinned_ultima_gpu(dv)
    if seed_out is not None:
        _clone_run_out(seed_out, dv.out)
    else:
        gpu_call(dv)
    as_v085_journal(dv, image_id or digest)
    dv.deepvariant.clear()
    dv.docker.clear()
    gpu_call(dv, *options)


@pytest.fixture
def dv(request, tmp_path, monkeypatch, linux_x86, ram, _default_sample):
    """Reads, Google's image in a fake Docker, 64 GiB of free RAM, and no
    run_deepvariant on PATH."""
    ram(64 * GIB)
    require_bare_name_fakes()
    fake = FakeDeepVariant(
        tmp_path / "deepvariant", CORE_TOOLS["samtools"], CORE_TOOLS["bcftools"]
    )
    docker = FakeDocker(tmp_path / "docker" / "bin", fake.bin)
    docker.add_image(deepvariant.DEFAULT_IMAGE)
    monkeypatch.setenv(
        "PATH", f"{docker.root.parent / 'bin'}{os.pathsep}{os.environ['PATH']}"
    )
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 64 * GIB)
    monkeypatch.setattr(containers, "OOM_EVENT_GRACE", 0)
    if uses_in_process_dv(request.node):
        enable_in_process_dv(monkeypatch, docker, fake)
    install_fast_htslib_queries(monkeypatch)
    clear_tool_caches()
    install_tool_version_cache(monkeypatch)
    return SimpleNamespace(
        sample=_default_sample,
        deepvariant=fake,
        docker=docker,
        out=tmp_path / "out",
        tmp=tmp_path,
    )


@pytest.fixture
def ultima_gpu(dv, monkeypatch, _ultima_sample):
    """Ultima reads on a GPU host: an RTX 3090 with nothing else on it, Docker's
    NVIDIA runtime and Google's ULTIMA GPU image, but no Parabricks."""
    dv.gpus = dv.tmp / "gpus.json"
    configure_ultima_gpu(dv.docker, dv.gpus)
    install_tool_version_cache(monkeypatch)
    dv.ultima = _ultima_sample
    return dv


@pytest.mark.parametrize("selection", [[], ["--model-type", "ULTIMA"]])
def test_ultima_reads_call_on_the_gpu_in_googles_ultima_gpu_image(
    ultima_gpu, selection
):
    gpu_call(ultima_gpu, *selection, "-r", "chr1:1-1500,chr1:1501-3000")

    calls = vcf_calls(ultima_gpu.out / "s_snp.indel.deepvariant.vcf.gz")
    assert calls == ultima_gpu.ultima.calls
    # contract: Parabricks has no ULTIMA model, so DeepVariant's own ULTIMA
    # model runs, in Google's GPU image, with call_variants on the GPU.
    assert dv_flags(ultima_gpu)["model_type"] == "ULTIMA"
    # contract: --gpu's comma-separated regions reach DeepVariant spaced.
    assert dv_flags(ultima_gpu)["regions"] == "chr1:1-1500 chr1:1501-3000"
    images = {r["image"] for r in ultima_gpu.docker.runs()}
    assert images == {deepvariant.DEFAULT_ULTIMA_GPU_IMAGE}
    assert gpu_stages(ultima_gpu) == [
        ("make_examples", None), ("call_variants", "all"),
        ("postprocess_variants", None),
    ]  # fmt: skip


def test_step_record_keeps_a_digest_pinned_image_reference_valid_597(
    ultima_gpu, _pinned_ultima_out
):
    _clone_run_out(_pinned_ultima_out, ultima_gpu.out)

    # #597: v0.8.5 recorded ref@sha256:X@sha256:X, which Docker can't parse.
    images = recorded_images(ultima_gpu)
    assert set(images) == set(STAGES)
    assert set(images.values()) == {deepvariant.DEFAULT_ULTIMA_GPU_IMAGE}


@pytest.mark.parametrize("image_id", [None, OTHER_DIGEST], ids=["A==B", "A!=B"])
def test_v085_journal_with_doubled_image_digest_resumes_without_rerun_597(
    ultima_gpu, _pinned_ultima_out, image_id
):
    resume_v085(ultima_gpu, image_id, seed_out=_pinned_ultima_out)

    assert ultima_gpu.deepvariant.stages() == []
    assert stage_runs(ultima_gpu) == []
    assert (
        vcf_calls(ultima_gpu.out / "s_snp.indel.deepvariant.vcf.gz")
        == ultima_gpu.ultima.calls
    )


def test_forced_rerun_of_v085_journal_records_the_valid_image_597(
    ultima_gpu, _pinned_ultima_out
):
    resume_v085(ultima_gpu, OTHER_DIGEST, "--force", seed_out=_pinned_ultima_out)

    assert ultima_gpu.deepvariant.stages() == STAGES
    images = recorded_images(ultima_gpu)
    assert set(images) == set(STAGES)
    assert set(images.values()) == {deepvariant.DEFAULT_ULTIMA_GPU_IMAGE}


def test_v085_interrupted_make_examples_keeps_its_shards_597(ultima_gpu):
    pinned_ultima_gpu(ultima_gpu)
    ultima_gpu.deepvariant.fail("make_examples", task=2, write=False)
    with pytest.raises(WGSExtractError):
        gpu_call(ultima_gpu)
    as_v085_journal(ultima_gpu, OTHER_DIGEST)
    ultima_gpu.deepvariant.fail(None)
    ultima_gpu.deepvariant.clear()
    ultima_gpu.docker.clear()

    gpu_call(ultima_gpu)

    (examples,) = ultima_gpu.deepvariant.runs("parallel")
    assert examples["tasks"][0] == "2"  # shards 0 and 1 are kept
    assert (
        vcf_calls(ultima_gpu.out / "s_snp.indel.deepvariant.vcf.gz")
        == ultima_gpu.ultima.calls
    )


def test_v085_journal_of_another_pinned_image_reruns_597(
    ultima_gpu, _pinned_ultima_out, monkeypatch
):
    pinned_ultima_gpu(ultima_gpu)
    _clone_run_out(_pinned_ultima_out, ultima_gpu.out)
    as_v085_journal(ultima_gpu, OTHER_DIGEST)
    other = "google/deepvariant:gh1100-ultima-gpu@" + OTHER_DIGEST
    ultima_gpu.docker.add_image(other, image_id=OTHER_DIGEST)
    monkeypatch.setitem(deepvariant.settings, "deepvariant_ultima_gpu_image", other)
    ultima_gpu.deepvariant.clear()
    ultima_gpu.docker.clear()

    gpu_call(ultima_gpu)

    assert ultima_gpu.deepvariant.stages() == STAGES
    assert set(recorded_images(ultima_gpu).values()) == {other}


def test_step_record_names_a_pullable_image_and_its_build_601(dv, _cpu_pinned_out):
    _clone_run_out(_cpu_pinned_out, dv.out)

    # #601: the record said google/deepvariant:1.10.0@<image ID>, which
    # Docker can't always pull; the image ID is now kept apart.
    records = recorded_params(dv)
    assert len(records) == len(STAGES)
    assert all(r == {"image": CPU_DIGEST, "image_id": CPU_ID} for r in records)


def test_locally_built_image_is_recorded_by_its_tag_and_build_601(dv):
    dv.docker.add_image(deepvariant.DEFAULT_IMAGE, image_id=CPU_ID)
    call(dv)

    records = recorded_params(dv)
    assert records
    assert all(
        r == {"image": deepvariant.DEFAULT_IMAGE, "image_id": CPU_ID} for r in records
    )


def test_pre601_journal_of_the_same_build_resumes_without_rerun_601(
    dv, _cpu_pinned_out
):
    dv.docker.add_image(
        deepvariant.DEFAULT_IMAGE, image_id=CPU_ID, repo_digests=(CPU_DIGEST,)
    )
    _clone_run_out(_cpu_pinned_out, dv.out)
    as_pre601_journal(dv, CPU_ID)
    dv.deepvariant.clear()

    rerun(dv)

    assert dv.deepvariant.stages() == []


@pytest.mark.parametrize(
    ("old_id", "resumed"), [(CPU_ID, ["2", "3"]), ("sha256:" + "e" * 64, None)]
)
def test_pre601_interrupted_make_examples_keeps_its_shards_601(dv, old_id, resumed):
    dv.docker.add_image(
        deepvariant.DEFAULT_IMAGE, image_id=CPU_ID, repo_digests=(CPU_DIGEST,)
    )
    dv.deepvariant.fail("make_examples", task=2, write=False)
    with pytest.raises(WGSExtractError):
        call(dv)
    as_pre601_journal(dv, old_id)

    rerun(dv)

    # Only a run of the same build may keep the finished shards.
    (examples,) = dv.deepvariant.runs("parallel")
    assert examples["tasks"] == (resumed or ["0", "1", "2", "3"])
    assert vcf_calls(dv.out / "s_snp.indel.deepvariant.vcf.gz") == dv.sample.calls


def test_pre601_journal_of_a_replaced_tag_reruns_601(dv, _cpu_pinned_out):
    dv.docker.add_image(
        deepvariant.DEFAULT_IMAGE, image_id=CPU_ID, repo_digests=(CPU_DIGEST,)
    )
    _clone_run_out(_cpu_pinned_out, dv.out)
    as_pre601_journal(dv, "sha256:" + "e" * 64)
    dv.deepvariant.clear()

    rerun(dv)

    assert dv.deepvariant.stages() == STAGES


def test_replaced_tag_reruns_601(dv):
    dv.docker.add_image(
        deepvariant.DEFAULT_IMAGE, image_id=CPU_ID, repo_digests=(CPU_DIGEST,)
    )
    call(dv)
    new_digest = "google/deepvariant@sha256:" + "f" * 64
    dv.docker.add_image(
        deepvariant.DEFAULT_IMAGE, image_id=OTHER_DIGEST, repo_digests=(new_digest,)
    )
    dv.deepvariant.clear()

    rerun(dv)

    assert dv.deepvariant.stages() == STAGES
    assert all(
        r == {"image": new_digest, "image_id": OTHER_DIGEST}
        for r in recorded_params(dv)
    )


@pytest.fixture
def gpu_preflight(tmp_path, monkeypatch, _ultima_sample):
    """GPU and Docker queries work via PATH; no fake container is run."""
    from wgsextract_cli.core import windows_arm64

    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: None)
    bindir = tmp_path / "bin"
    docker = FakeDocker(bindir, tmp_path / "image")
    gpus = tmp_path / "gpus.json"
    configure_ultima_gpu(docker, gpus)
    expose_tool_fakes(monkeypatch, bindir, "docker", "nvidia-smi")
    enable_in_process_dv(monkeypatch, docker, gpus=gpus)
    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        _platform_support, "platform", SimpleNamespace(machine=lambda: "x86_64")
    )
    monkeypatch.setattr(deepvariant, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(
        dv_models, "platform", SimpleNamespace(machine=lambda: "x86_64")
    )
    monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    install_tool_version_cache(monkeypatch)
    return SimpleNamespace(
        sample=_ultima_sample,
        ultima=_ultima_sample,
        docker=docker,
        gpus=gpus,
        out=tmp_path / "out",
    )


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("no driver", "No NVIDIA GPU driver"),
        ("no nvidia runtime", "NVIDIA runtime"),
        ("broken driver", "nvidia-smi failed.*couldn't communicate"),
        ("no gpu", "lists no NVIDIA GPU"),
        ("no image", "docker pull google/deepvariant:gh1100-ultima-gpu@sha256:"),
    ],
)
def test_ultima_gpu_setup_problems_are_named_before_any_work(
    gpu_preflight, monkeypatch, problem, message
):
    if problem == "no driver":
        without_gpu_driver(monkeypatch)
    elif problem == "broken driver":
        set_gpus(
            gpu_preflight.gpus, error="NVIDIA-SMI couldn't communicate with the driver"
        )
    elif problem == "no gpu":
        set_gpus(gpu_preflight.gpus)
    elif problem == "no nvidia runtime":
        gpu_preflight.docker.set(runtimes='{"runc":{}}')
    else:
        gpu_preflight.docker.set(images={})
    with pytest.raises(MissingDependencyError, match=message):
        gpu_call(gpu_preflight)
    assert gpu_preflight.docker.runs() == []


@pytest.mark.parametrize(
    ("system", "machine"),
    [("darwin", "arm64"), ("linux", "aarch64"), ("win32", "AMD64")],
)
def test_ultima_gpu_needs_x86_64_linux(gpu_preflight, monkeypatch, system, machine):
    monkeypatch.setattr(_platform_support.platform, "machine", lambda: machine)
    monkeypatch.setattr(_platform_support.sys, "platform", system)
    monkeypatch.setattr(deepvariant.sys, "platform", system)
    monkeypatch.setattr(dv_models.platform, "machine", lambda: machine)
    with pytest.raises(UsageError, match="--gpu is not supported"):
        gpu_call(gpu_preflight, "--model-type", "ULTIMA")
    assert gpu_preflight.docker.runs() == []


def test_a_busy_gpu_stops_before_call_variants_and_a_rerun_resumes(ultima_gpu):
    # measured (#358, RTX 3090): call_variants ran out of memory with 6,461 MiB
    # free and finished with 7,485 MiB free.
    set_gpus(ultima_gpu.gpus, (24_576, 24_576 - 6_461))
    with pytest.raises(WGSExtractError, match="free memory on each GPU"):
        gpu_call(ultima_gpu)
    assert ultima_gpu.deepvariant.stages() == ["make_examples"]

    set_gpus(ultima_gpu.gpus, (24_576, 24_576 - 7_485))
    rerun(ultima_gpu, "--gpu", reads=ultima_gpu.ultima.bam)
    assert ultima_gpu.deepvariant.stages() == ["call_variants", "postprocess_variants"]

    # A finished run needs no GPU to be kept, nor does a plan.
    set_gpus(ultima_gpu.gpus, (24_576, 23_500))
    rerun(ultima_gpu, "--gpu", reads=ultima_gpu.ultima.bam)
    rerun(ultima_gpu, "--gpu", "--dry-run", reads=ultima_gpu.ultima.bam)
    assert ultima_gpu.deepvariant.stages() == []


def test_a_busy_gpu_beside_an_idle_one_is_refused(ultima_gpu):
    # #488 review: call_variants' container gets every GPU, so the idle one
    # doesn't make room on the busy one.
    set_gpus(ultima_gpu.gpus, (24_576, 23_500), (24_576, 0))
    with pytest.raises(WGSExtractError, match="free memory on each GPU"):
        gpu_call(ultima_gpu)
    assert ultima_gpu.deepvariant.stages() == ["make_examples"]


def test_a_spaced_gpu_region_is_refused_before_reading_anything(gpu_preflight):
    # #488 review: serve --allow checks "/a.bed /b.bed" as one comma item, which
    # the depth check and DeepVariant would read as two files.
    with pytest.raises(UsageError, match="separated by commas"):
        gpu_call(gpu_preflight, "-r", "chr1:1-1500 chr1:1501-3000")
    assert gpu_preflight.docker.runs() == []
    assert not gpu_preflight.out.exists()


def test_no_gpu_memory_check_runs_on_a_busy_gpu_with_a_warning(ultima_gpu):
    set_gpus(ultima_gpu.gpus, (24_576, 23_500))
    result = api.call.small(
        api.CallSmallParams(caller="deepvariant",
            input=Path(ultima_gpu.ultima.bam), ref=Path(ultima_gpu.sample.ref),
            outdir=ultima_gpu.out, gpu=True, no_gpu_memory_check=True,
        )
    )  # fmt: skip
    assert "deepvariant_gpu_memory" in [w.code for w in result.warnings]
    assert (ultima_gpu.out / "s_snp.indel.deepvariant.vcf.gz").is_file()


@pytest.mark.parametrize(("batch_size", "warned"), [(2048, True), (1024, False)])
def test_ultima_gpu_warns_that_the_memory_check_assumes_the_default_batch(
    ultima_gpu, batch_size, warned
):
    # #496: the 7.3 GiB check was measured at call_variants' default batch.
    assert batch_warned(ultima_gpu_run(ultima_gpu, batch_size=batch_size)) is warned
    assert ultima_gpu.deepvariant.stages() == [
        "make_examples", "call_variants", "postprocess_variants",
    ]  # fmt: skip


def test_a_finished_rerun_has_no_batch_warning(ultima_gpu):
    # #497 review: the rerun's call_variants doesn't run, nor its check.
    assert batch_warned(ultima_gpu_run(ultima_gpu, batch_size=2048))
    ultima_gpu.deepvariant.clear()
    assert not batch_warned(ultima_gpu_run(ultima_gpu, batch_size=2048))
    assert ultima_gpu.deepvariant.stages() == []


def test_a_bypassed_memory_check_has_no_batch_warning(ultima_gpu):
    # #497 review: --no-gpu-memory-check doesn't apply the check to the batch.
    result = ultima_gpu_run(ultima_gpu, batch_size=2048, no_gpu_memory_check=True)
    assert not batch_warned(result)
    assert "call_variants" in ultima_gpu.deepvariant.stages()


def test_a_gpu_plan_needs_no_gpu_driver(ultima_gpu, monkeypatch, capsys):
    without_gpu_driver(monkeypatch)
    gpu_call(ultima_gpu, "--dry-run")
    assert re.search(r"call_variants +run", capsys.readouterr().out)
    assert ultima_gpu.deepvariant.stages() == []


def test_deepvariant_states_its_host_requirement_and_refuses_too_little_ram(
    dv, monkeypatch, ram, caplog
):
    """#690: the whole-genome DeepVariant run of #431 found its RAM need by
    running into it. It now states disk, RAM and time before it starts,
    warns when its settings need more RAM than this computer has, and
    refuses one with less than it needs on one thread at a batch of 256,
    unless --no-preflight."""
    caplog.set_level("INFO")
    ram(12 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 12 * GIB)
    call(dv)
    assert re.search(
        r"this DeepVariant run needs \S+ GiB disk on .*, ~\d+ GiB RAM, "
        r"~[\d.]+ (h|min) on 4 threads",
        caplog.text,
    )
    assert "it may swap or be killed" in caplog.text
    assert dv.deepvariant.runs("make_examples")

    ram(4 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 4 * GIB)
    dv.deepvariant.clear()
    with pytest.raises(
        WGSExtractError,
        match=r"at least ~[\d.]+ GiB RAM, but this computer has 4\.0 GiB",
    ):
        call(dv, out=dv.tmp / "small")
    assert dv.deepvariant.runs("make_examples") == []
    call(dv, "--no-preflight", out=dv.tmp / "small")
    assert dv.deepvariant.runs("make_examples")


def test_deepvariant_rerun_with_finished_stages_warns_instead_of_refusing(
    dv, monkeypatch, ram, caplog
):
    """#690 review: a rerun that keeps finished stages printed no host
    requirement; it now does, and warns of a shortfall without refusing,
    since the kept stages need less than a fresh run."""
    dv.deepvariant.fail("call_variants")
    with pytest.raises(WGSExtractError):
        call(dv)
    ram(4 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 4 * GIB)
    caplog.clear()
    with caplog.at_level("INFO"):
        rerun(dv)
    assert "this DeepVariant run needs" in caplog.text
    assert "Running anyway (finished stages are kept)" in caplog.text
    assert dv.deepvariant.stages() == ["call_variants", "postprocess_variants"]


@pytest.mark.parametrize(
    ("cap", "engine", "subject", "has", "advice"),
    [
        (
            None,
            2 * GIB,
            "Docker",
            "Docker has 2.0 GiB",
            "Increase the memory available to Docker for this run.",
        ),
        (
            4 * GIB,
            2 * GIB,
            "Docker",
            "Docker has 2.0 GiB",
            "Increase the memory available to Docker for this run.",
        ),
        (
            2 * GIB,
            3 * GIB,
            "The process or container memory allowance",
            "the process or container memory allowance is 2.0 GiB",
            "Increase the process or container memory allowance for this run.",
        ),
        (
            2 * GIB,
            2 * GIB,
            "The process or container memory allowance",
            "the process or container memory allowance is 2.0 GiB",
            "Increase the process or container memory allowance for this run.",
        ),
    ],
)
def test_deepvariant_names_docker_memory_allowance_2965(
    dv, monkeypatch, cap, engine, subject, has, advice
):
    memory_probes(monkeypatch, physical=15 * GIB, cap=cap)
    # The command fixture disables cgroup probes; supply its effective capacity
    # through the public probe. The central tests exercise the OS file reads.
    monkeypatch.setattr(alignment_memory, "total_memory", lambda: cap or 15 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: cap or 15 * GIB)
    dv.docker.set(mem_total=engine)
    with pytest.raises(WGSExtractError) as error:
        call(dv)
    assert str(error.value) == (
        f"{subject} can't meet this DeepVariant run's requirement: it needs "
        f"at least ~6.5 GiB RAM, but {has}. {advice} "
        "Rerun with --no-preflight to override (not recommended)."
    )
    assert dv.deepvariant.runs("make_examples") == []


@pytest.mark.parametrize("limited", [False, True])
def test_deepvariant_batch_size_can_resolve_floor_refusal_2965(
    dv, monkeypatch, ram, limited
):
    ram(15 * GIB if limited else 4 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 4 * GIB)
    dv.docker.set(mem_total=4 * GIB)
    subject = "Docker" if limited else "This computer"
    has = "Docker" if limited else "this computer"
    with pytest.raises(WGSExtractError) as error:
        call(dv)
    # #2965: only batch size can lower the one-thread admission floor.
    assert str(error.value) == (
        f"{subject} can't meet this DeepVariant run's requirement: it needs "
        f"at least ~6.5 GiB RAM, but {has} has 4.0 GiB. Lower --batch-size. "
        "Rerun with --no-preflight to override (not recommended)."
    )
    assert dv.deepvariant.stages() == []
    call(dv, "--batch-size", "64")
    assert dv.deepvariant.stages() == STAGES


def test_deepvariant_arm64_batch_size_can_resolve_floor_refusal_2965(
    arm64, monkeypatch
):
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 8 * GIB)
    arm64.docker.set(mem_total=8 * GIB)
    with pytest.raises(WGSExtractError) as error:
        call(arm64)
    assert str(error.value) == (
        "Docker can't meet this DeepVariant run's requirement: it needs "
        "at least ~11 GiB RAM, but Docker has 8.0 GiB. Lower --batch-size. "
        "Rerun with --no-preflight to override (not recommended)."
    )
    assert arm64.deepvariant.stages() == []
    call(arm64, "--batch-size", "128")
    assert arm64.deepvariant.stages() == STAGES


@pytest.mark.parametrize(
    ("limited", "offset"),
    # The exact minimum is allowed for either limiting resource; each still
    # gets its own advice assertion one byte below the minimum.
    [(False, -1), (False, 0), (True, -1), (True, 0)],
)
def test_deepvariant_batch_one_minimum_boundary_2965(
    dv, monkeypatch, ram, offset, limited
):
    # x86 inference: 2 GiB + 14 GiB / 1024, plus 1 GiB driver headroom.
    capacity = 3 * GIB + 14 * GIB // 1024 + offset
    ram(15 * GIB if limited else capacity)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: capacity)
    dv.docker.set(mem_total=capacity)
    advice = (
        "Lower --batch-size."
        if offset >= 0
        else "Increase the memory available to Docker for this run."
        if limited
        else "Use a computer with more memory for this run."
    )
    subject = "Docker" if limited else "This computer"
    has = "Docker" if limited else "this computer"
    with pytest.raises(WGSExtractError) as error:
        call(dv)
    assert str(error.value) == (
        f"{subject} can't meet this DeepVariant run's requirement: it needs "
        f"at least ~6.5 GiB RAM, but {has} has 3.0 GiB. {advice} "
        "Rerun with --no-preflight to override (not recommended)."
    )
    if offset < 0:
        with pytest.raises(WGSExtractError) as error:
            call(dv, "--batch-size", "1")
        assert str(error.value) == (
            f"{subject} can't meet this DeepVariant run's requirement: it needs "
            f"at least ~3.1 GiB RAM, but {has} has 3.0 GiB. {advice} "
            "Rerun with --no-preflight to override (not recommended)."
        )
        assert dv.deepvariant.stages() == []
    else:
        call(dv, "--batch-size", "1")
        assert dv.deepvariant.stages() == STAGES


@pytest.mark.parametrize("limited", [False, True])
def test_deepvariant_native_unknown_minimum_keeps_flag_advice_2965(
    linux_native, monkeypatch, ram, limited
):
    ram(15 * GIB if limited else 2 * GIB)
    monkeypatch.setattr(alignment_memory, "total_memory", lambda: 2 * GIB)
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 2 * GIB)
    subject = (
        "The process or container memory allowance" if limited else "This computer"
    )
    has = (
        "the process or container memory allowance is"
        if limited
        else "this computer has"
    )
    with pytest.raises(WGSExtractError) as error:
        call(linux_native)
    assert str(error.value) == (
        f"{subject} can't meet this DeepVariant run's requirement: it needs "
        f"at least ~5 GiB RAM, but {has} 2.0 GiB. Lower --batch-size or --threads. "
        "Rerun with --no-preflight to override (not recommended)."
    )
    assert linux_native.deepvariant.stages() == []
