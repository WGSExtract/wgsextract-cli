"""Focused deepvariant native regressions."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests._vcf_cli_helpers import fast_run_wgsextract
from tests.cli_helpers import run_wgsextract
from tests.disk_volumes import GIB
from tests.fakes.gpu import set_gpus
from tests.fakes.in_process_dv import real_dv_subprocess
from tests.fakes.parabricks import FakeParabricks
from tests.fakes.pixi import FakePixi
from tests.htslib_helpers import sam_to_bam, snp_sample, vcf_calls, write_fasta
from tests.test_deepvariant import (
    ONT,
    STAGES,
    ULTIMA,
    _mac_sysctl,
    as_cram,
    call,
    native_inference,
    other_sample,
    rerun,
    visible,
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
    dv as dv,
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
from tests.test_deepvariant import (
    ultima_gpu as ultima_gpu,
)
from wgsextract_cli.api._specs.call_variants import VcfDeepvariantParams
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.commands.call.deepvariant_readiness import deepvariant_items
from wgsextract_cli.core import (
    native_deepvariant,
    parabricks,
)
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.readiness.model import INCOMPATIBLE, RUNNABLE
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_command,
)


@pytest.mark.real_config
@pytest.mark.parametrize(
    "region", [None, "chr1:900-1600"], ids=["whole-genome", "region"]
)
def test_1061_native_cram_missing_ur_keeps_the_planted_variants(
    tmp_path, monkeypatch, region
):
    """The real native reader returned success with an empty VCF on a bad UR."""
    binary = native_deepvariant.installed()
    if binary is None:
        pytest.skip("native DeepVariant and configured weights required")
    native_deepvariant.require(binary, "WGS")
    sample = snp_sample(tmp_path / "sample")
    reference = tmp_path / "supplied.fa"
    shutil.copyfile(sample.ref, reference)
    shutil.copyfile(sample.ref + ".fai", str(reference) + ".fai")
    for path in Path(sample.ref).parent.glob("ref.fa*"):
        path.unlink()
    monkeypatch.setenv("REF_PATH", str(tmp_path / "missing"))
    monkeypatch.setenv("REF_CACHE", str(tmp_path / "missing-cache"))
    out = tmp_path / "calls"
    run_wgsextract(
        "call",
        "small",
        "--caller",
        "deepvariant",
        "--input",
        sample.cram,
        "--ref",
        str(reference),
        "--outdir",
        str(out),
        "--threads",
        "2",
        "--model-type",
        "WGS",
        *(["--region", region] if region else []),
    )
    assert vcf_calls(out / "s_snp.indel.deepvariant.vcf.gz") == sample.calls
    assert not (out / deepvariant.WORK_DIRECTORY).exists()


@pytest.mark.parametrize("gpu", [False, True], ids=["cpu", "cuda"])
def test_1061_native_cram_missing_ur_still_calls_variants(
    linux_native, monkeypatch, gpu
):
    sample = linux_native.sample
    cram = sample.cram
    reference = Path(sample.ref).with_name("supplied.fa")
    shutil.copyfile(sample.ref, reference)
    shutil.copyfile(sample.ref + ".fai", str(reference) + ".fai")
    for path in Path(sample.ref).parent.glob("ref.fa*"):
        path.unlink()
    sample.ref = str(reference)
    monkeypatch.setenv("REF_PATH", str(linux_native.tmp / "missing"))
    monkeypatch.setenv("REF_CACHE", str(linux_native.tmp / "missing-cache"))
    call(linux_native, *(["--gpu"] if gpu else []), reads=cram, threads="2")
    assert (
        vcf_calls(linux_native.out / "s_snp.indel.deepvariant.vcf.gz") == sample.calls
    )
    assert not (linux_native.out / deepvariant.WORK_DIRECTORY).exists()


def test_1061_interrupted_cache_is_reclaimed_before_disk_preflight(
    linux_native, monkeypatch
):
    work = linux_native.out / deepvariant.WORK_DIRECTORY
    work.mkdir(parents=True)
    marker = linux_native.tmp / "abandoned-cache"
    crashed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sys\nfrom pathlib import Path\n"
            "from wgsextract_cli.core.alignment.cram_reference import cram_reference_cache\n"
            "with cram_reference_cache(sys.argv[1], sys.argv[2], Path(sys.argv[3])) as cache:\n"
            "    Path(sys.argv[4]).write_text(str(cache))\n"
            "    os._exit(23)\n",
            linux_native.sample.cram,
            linux_native.sample.ref,
            str(work),
            str(marker),
        ],
        check=False,
    )
    assert crashed.returncode == 23
    abandoned = Path(marker.read_text(encoding="utf-8"))
    assert abandoned.is_dir()
    call(linux_native, "--dry-run", reads=linux_native.sample.cram, threads="2")
    assert abandoned.is_dir()
    real_usage = shutil.disk_usage

    def usage(path):
        space = real_usage(path)
        return space._replace(free=0) if abandoned.exists() else space

    monkeypatch.setattr(shutil, "disk_usage", usage)
    call(linux_native, reads=linux_native.sample.cram, threads="2")
    assert (
        vcf_calls(linux_native.out / "s_snp.indel.deepvariant.vcf.gz")
        == linux_native.sample.calls
    )
    assert not work.exists()


@pytest.mark.parametrize(
    ("configured", "message"),
    [
        (None, "Native DeepVariant image isn't installed"),
        (deepvariant.DEFAULT_IMAGE, "is linux/amd64.*AVX.*exit 134"),
    ],
    ids=["default", "configured-google-image"],
)
def test_apple_silicon_refuses_googles_amd64_image_before_any_container(
    apple, monkeypatch, configured, message
):
    """Google's amd64 image aborts under Docker Desktop's emulation (no AVX):
    refuse up front and name what does run on a Mac."""
    if configured:
        monkeypatch.setitem(deepvariant.settings, "deepvariant_image", configured)
    with pytest.raises(WGSExtractError, match=message) as error:
        call(apple)
    for alternative in (
        "call small --caller clair3",
        "call small",
        "x86-64 host",
        "build.sh",
    ):
        assert alternative in str(error.value)
    assert "docker pull" not in str(error.value)
    assert apple.docker.runs() == []
    assert not apple.out.exists() or visible(apple.out) == []


def test_apple_silicon_runs_the_native_arm64_image(apple):
    apple.docker.add_image(deepvariant.DEFAULT_ARM64_IMAGE, platform="linux/arm64")
    call(apple)
    assert {r["image"] for r in apple.docker.runs()} == {
        deepvariant.DEFAULT_ARM64_IMAGE
    }
    assert visible(apple.out) == [
        "s_snp.indel.deepvariant.vcf.gz",
        "s_snp.indel.deepvariant.vcf.gz.tbi",
    ]


def test_apple_silicon_calls_with_wgse_deepvariant_without_docker_647(mac_native):
    call(mac_native)
    assert mac_native.docker.runs() == []
    assert mac_native.deepvariant.stages() == STAGES
    out = mac_native.out
    assert visible(out) == [
        "s_snp.indel.deepvariant.vcf.gz",
        "s_snp.indel.deepvariant.vcf.gz.tbi",
    ]
    assert vcf_calls(out / "s_snp.indel.deepvariant.vcf.gz") == mac_native.sample.calls


def test_wgse_deepvariant_resumes_after_a_failed_stage_647(mac_native):
    mac_native.deepvariant.fail("call_variants")
    with pytest.raises(WGSExtractError, match="rerun the same command to resume"):
        call(mac_native)
    rerun(mac_native)
    assert mac_native.deepvariant.stages() == ["call_variants", "postprocess_variants"]
    assert (
        vcf_calls(mac_native.out / "s_snp.indel.deepvariant.vcf.gz")
        == mac_native.sample.calls
    )


@pytest.mark.parametrize(
    "lost, failed, redone",
    [
        ("examples.tfrecord-00001-of-00004.gz", "call_variants", STAGES),
        ("small_cvo.tfrecord-00000-of-00004", "postprocess_variants", STAGES),
        ("cvo.tfrecord", "postprocess_variants", STAGES[1:]),
    ],
)
def test_3087_a_resume_redoes_a_stage_that_lost_a_record_count(
    mac_native, lost, failed, redone
):
    mac_native.deepvariant.fail(failed, write=False)
    with pytest.raises(WGSExtractError):
        call(mac_native)
    work = mac_native.out / deepvariant.WORK_DIRECTORY
    (work / f".{lost}.wgse-count").unlink()
    rerun(mac_native)
    assert mac_native.deepvariant.stages() == redone
    out = mac_native.out / "s_snp.indel.deepvariant.vcf.gz"
    assert vcf_calls(out) == mac_native.sample.calls


def test_3087_a_run_never_accepts_its_own_files_without_record_counts(mac_native):
    call(mac_native)
    runs = mac_native.deepvariant.runs()
    assert [r["tool"].split()[1] for r in runs] == ["run", *STAGES]
    # contract: this flag is for files older than the counts, never for the CLI's own.
    assert not any("allow_missing_record_counts" in r["opts"] for r in runs)


def test_wgse_deepvariant_gets_a_selection_as_one_bed_of_its_intervals_647(
    mac_native,
):
    bed = mac_native.tmp / "panel.bed"
    bed.write_text(
        "chr1\t1400\t1600\nchr1\t899\t1100\nchr1\t1050\t1200\n", encoding="utf-8"
    )
    call(mac_native, "-r", f"{bed} chr1:2001-2100")
    examples = mac_native.deepvariant.runs("wgse-deepvariant make_examples")[0]
    # contract: wgse-deepvariant calls the selection's merged intervals, in order.
    assert examples["regions_bed"] == (
        "chr1\t899\t1200\nchr1\t1400\t1600\nchr1\t2000\t2100\n"
    )
    assert (mac_native.out / "s_snp.indel.deepvariant.vcf.gz").exists()


@real_dv_subprocess
def test_wgse_deepvariant_calls_a_selection_too_big_for_a_command_line_647(
    mac_native,
):
    """A 100,000-interval BED (exome-sized) once became one --regions
    argument longer than macOS's 1 MiB command-line limit: Argument list too
    long, reported as a stage to resume that failed again on every rerun."""
    sample, work = mac_native.sample, mac_native.tmp / "wide"
    chr1 = Path(sample.ref).read_text(encoding="utf-8").split("\n")[1]
    ref = write_fasta(work / "ref.fa", {"chr1": chr1, "chrW": "ACGT" * 75_000})
    header = run_command(
        ["samtools", "view", "-H", sample.bam], capture_output=True
    ).stdout.splitlines()
    body = run_command(["samtools", "view", sample.bam], capture_output=True).stdout
    header.insert(2, "@SQ\tSN:chrW\tLN:300000")
    bam = sam_to_bam(header + body.splitlines(), work / "wide.bam")
    bed = work / "exome.bed"
    bed.write_text(
        "".join(f"chrW\t{i}\t{i + 1}\n" for i in range(0, 300_000, 3)), encoding="utf-8"
    )
    run_wgsextract(
        "call", "small", "--caller", "deepvariant", "--input", bam, "--ref", str(ref),
        "--outdir", str(mac_native.out), "--threads", "2", "-r", str(bed),
    )  # fmt: skip
    assert mac_native.deepvariant.stages() == STAGES
    assert (mac_native.out / "wide_snp.indel.deepvariant.vcf.gz").exists()


def test_wgse_deepvariant_reruns_for_a_changed_selection_647(mac_native):
    bed = mac_native.tmp / "panel.bed"
    bed.write_text("chr1\t899\t1100\n", encoding="utf-8")
    call(mac_native, "-r", str(bed))
    bed.write_text("chr1\t899\t1600\n", encoding="utf-8")
    rerun(mac_native, "-r", str(bed))
    assert mac_native.deepvariant.stages() == STAGES


def test_deepvariant_native_off_keeps_the_docker_image_647(mac_native, monkeypatch):
    monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    mac_native.docker.add_image(deepvariant.DEFAULT_ARM64_IMAGE, platform="linux/arm64")
    call(mac_native)
    assert mac_native.deepvariant.runs("wgse-deepvariant make_examples") == []
    assert {r["image"] for r in mac_native.docker.runs()} == {
        deepvariant.DEFAULT_ARM64_IMAGE
    }


def test_wgse_deepvariant_reads_cram_31_without_staging_647(mac_native):
    cram = as_cram(mac_native.sample, "3.1")
    call(mac_native, reads=cram)
    reads = mac_native.deepvariant.runs("wgse-deepvariant make_examples")[0]["opts"]
    assert reads["reads"] == cram
    assert (
        vcf_calls(mac_native.out / "v3.1_snp.indel.deepvariant.vcf.gz")
        == mac_native.sample.calls
    )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("unset", "deepvariant_weights isn't set"),
        ("missing", "wgs.dvw is missing"),
        ("changed", "isn't the published one"),
    ],
)
def test_wgse_deepvariant_needs_its_published_weights_647(
    mac_native, monkeypatch, change, message
):
    if change == "unset":
        monkeypatch.setitem(deepvariant.settings, "deepvariant_weights", None)
    elif change == "missing":
        (mac_native.weights / "wgs.dvw").unlink()
    else:
        (mac_native.weights / "wgs_small_weights" / "layer_2_bias.npy").write_text(
            "x", encoding="utf-8"
        )
    with pytest.raises(WGSExtractError, match=message) as error:
        call(mac_native)
    assert "native/deepvariant/README.md" in str(error.value)
    assert mac_native.deepvariant.stages() == []


@pytest.mark.parametrize(
    "selection", [("--wes",), ("--pacbio",), ("--checkpoint", "x")]
)
def test_wgse_deepvariant_refuses_unqualified_models_647(mac_native, selection):
    with pytest.raises(WGSExtractError, match="only the WGS model"):
        call(mac_native, *selection)
    assert mac_native.deepvariant.stages() == []
    assert mac_native.docker.runs() == []


def test_wgse_deepvariant_fits_a_16_gb_mac_647(mac_native, monkeypatch):
    """The Linux ARM64 image's TensorFlow call_variants needs ~27 GiB; the
    Mac build's GPU batch follows the Mac's memory and fits 16 GB."""
    monkeypatch.setattr(alignment_memory, "available_memory", lambda: 10 * GIB)
    total = SimpleNamespace(total=16 * GIB, available=10 * GIB)
    monkeypatch.setattr(native_deepvariant.psutil, "virtual_memory", lambda: total)
    call(mac_native)
    planned = mac_native.deepvariant.runs("wgse-deepvariant call_variants")[0]
    assert planned["opts"]["batch_size"] == "512"
    assert (mac_native.out / "s_snp.indel.deepvariant.vcf.gz").exists()


def test_wgse_deepvariant_0_1_0_is_refused_for_its_pileup_drift_647(mac_native):
    """0.1.0 didn't trim reads to the pileup window, so 20 HG003 records
    differed from Google's VCF; 0.1.1 is the first build that matches."""
    state = json.loads(
        (mac_native.deepvariant.root / "state.json").read_text(encoding="utf-8")
    )
    state["wgse_version"] = "0.1.0"
    (mac_native.deepvariant.root / "state.json").write_text(
        json.dumps(state), encoding="utf-8"
    )
    with pytest.raises(WGSExtractError, match=r"0\.1\.0 is too old.*0\.1\.1 or later"):
        call(mac_native)
    assert not (mac_native.out / "s_snp.indel.deepvariant.vcf.gz").exists()


def test_linux_calls_with_wgse_deepvariant_on_the_cpu_without_docker_719(
    linux_native,
):
    call(linux_native)
    assert linux_native.docker.runs() == []
    assert linux_native.deepvariant.stages() == STAGES
    # contract: without --gpu, call_variants never takes the GPU.
    assert native_inference(linux_native)["inference_backend"] == "cpu"
    out = linux_native.out
    assert visible(out) == [
        "s_snp.indel.deepvariant.vcf.gz",
        "s_snp.indel.deepvariant.vcf.gz.tbi",
    ]
    assert (
        vcf_calls(out / "s_snp.indel.deepvariant.vcf.gz") == linux_native.sample.calls
    )


def test_gpu_calls_with_wgse_deepvariant_on_cuda_without_parabricks_719(
    linux_native,
):
    call(linux_native, "--gpu", "-r", "chr1:1-1500,chr1:1501-3000")
    assert linux_native.docker.runs() == []
    # contract: --gpu runs call_variants on CUDA, never silently on the CPU.
    assert native_inference(linux_native)["inference_backend"] == "cuda"
    calls = vcf_calls(linux_native.out / "s_snp.indel.deepvariant.vcf.gz")
    assert calls == linux_native.sample.calls


def test_gpu_finds_wgse_deepvariant_in_its_pixi_environment_719(
    linux_native, monkeypatch
):
    """`pixi install -e deepvariant` puts wgse-deepvariant in the workspace's
    deepvariant environment, not on PATH; --gpu runs it from there."""
    pixi = FakePixi(linux_native.tmp / "pixi", None)
    bindir = pixi.env("deepvariant") / "bin"
    for tool in linux_native.deepvariant.native_bin.iterdir():
        shutil.move(tool, bindir / tool.name)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    clear_tool_caches()
    call(linux_native, "--gpu", "-r", "chr1:1-1500,chr1:1501-3000")
    assert linux_native.docker.runs() == []
    assert native_inference(linux_native)["inference_backend"] == "cuda"
    calls = vcf_calls(linux_native.out / "s_snp.indel.deepvariant.vcf.gz")
    assert calls == linux_native.sample.calls


def test_an_unfinished_pixi_install_keeps_googles_image_719(linux_native, monkeypatch):
    """#748 review: an interrupted `pixi install -e deepvariant` can leave the
    binary without its libraries; only a finished install is used."""
    pixi = FakePixi(linux_native.tmp / "pixi", None)
    bindir = pixi.env("deepvariant", installed=False) / "bin"
    for tool in linux_native.deepvariant.native_bin.iterdir():
        shutil.move(tool, bindir / tool.name)
    monkeypatch.setenv("PIXI_EXE", str(pixi.exe))
    monkeypatch.delenv("PIXI_ENVIRONMENT_NAME", raising=False)
    clear_tool_caches()
    call(linux_native)
    assert linux_native.deepvariant.runs("wgse-deepvariant call_variants") == []
    assert linux_native.docker.runs() != []


def test_gpu_with_deepvariant_native_off_runs_parabricks_719(
    linux_native, monkeypatch, ram
):
    ram(128 * 10**9)  # above Parabricks' RAM floor
    monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    host = FakeParabricks(linux_native.tmp / "gpu", parabricks.DEFAULT_IMAGE)
    monkeypatch.setenv("PATH", f"{host.bin}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    call(linux_native, "--gpu")
    assert [tool for tool, _ in host.runs()] == ["deepvariant"]
    assert linux_native.deepvariant.runs("wgse-deepvariant run") == []


@pytest.mark.parametrize("gpu", [False, True], ids=["google", "parabricks"])
@pytest.mark.parametrize("read_type", ["CCS", "SUBREAD", "explicit-CLR"])
def test_3060_container_pacbio_model(dv, monkeypatch, ram, gpu, read_type):
    monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    host = None
    if gpu:
        ram(128 * 10**9)
        host = FakeParabricks(dv.tmp / "gpu", parabricks.DEFAULT_IMAGE)
        monkeypatch.setenv("PATH", f"{host.bin}{os.pathsep}{os.environ['PATH']}")
        clear_tool_caches()
    hifi = read_type == "CCS"
    dv.sample = other_sample(dv, HIFI if hifi else CLR)
    options = ["--gpu"] if gpu else []
    pacbio = read_type == "explicit-CLR"
    if pacbio:
        options.append("--pacbio")
    params = VcfDeepvariantParams(input=Path(dv.sample.bam), gpu=gpu, pacbio=pacbio)

    if hifi:
        call(dv, *options)
        if host:
            ((tool, args),) = host.runs()
            assert tool == "deepvariant"
            assert "--mode" in args and args[args.index("--mode") + 1] == "pacbio"
        else:
            (plan,) = dv.deepvariant.runs("run_deepvariant")
            assert plan["opts"]["model_type"] == "PACBIO"
        (backend,) = [
            item
            for item in deepvariant_items(params, dv.sample.ref)
            if item.kind == "backend"
        ]
        assert (backend.status, backend.evidence["model_type"]) == (RUNNABLE, "PACBIO")
    else:
        with pytest.raises(WGSExtractError, match="no model for CLR"):
            call(dv, *options)
        assert (host.runs() if host else dv.docker.runs()) == []
        items = deepvariant_items(params, dv.sample.ref)
        (failure,) = [item for item in items if item.status == INCOMPATIBLE]
        assert "no model for CLR" in failure.detail
        assert not any(item.kind == "backend" for item in items)


@pytest.mark.parametrize(
    ("groups", "found"),
    [
        (["READTYPE=CCS", ""], "READTYPE CCS, and some name none"),
        ([""], "name no READTYPE"),
        (["READTYPE=UNKNOWN"], "name no READTYPE"),
    ],
)
def test_3060_pacbio_model_needs_every_read_group_to_say_hifi(
    dv, monkeypatch, groups, found
):
    monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    header = "\n".join(
        f"@RG\tID:rg{i or ''}\tSM:S\tPL:PACBIO" + (f"\tDS:{ds}" if ds else "")
        for i, ds in enumerate(groups)
    )
    dv.sample = other_sample(dv, header)

    with pytest.raises(WGSExtractError, match=found) as error:
        call(dv)
    assert "--pacbio" in str(error.value)
    assert dv.docker.runs() == []

    call(dv, "--pacbio")  # the user's choice
    (plan,) = dv.deepvariant.runs("run_deepvariant")
    assert plan["opts"]["model_type"] == "PACBIO"


@pytest.mark.parametrize(
    ("groups", "option", "override"),
    [
        (["PACBIO\tDS:READTYPE=CCS", "PACBIO\tDS:READTYPE=SUBREAD"], None, None),
        (["PACBIO\tDS:READTYPE=CCS;BINDINGKIT=1 READTYPE=SUBREAD;X=1"], None, None),
        (["PACBIO\tDS:READTYPE=SUBREAD;X=1 READTYPE=CCS"], None, None),
        (["PACBIO", "PACBIO\tDS:READTYPE=SUBREAD"], None, None),
        (["ILLUMINA", "PACBIO\tDS:READTYPE=SUBREAD"], None, None),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], None, None),
        (["PACBIO\tDS:READTYPE=CCS", "PACBIO\tDS:READTYPE=SUBREAD"], "--pacbio", None),
        (
            ["PACBIO\tDS:READTYPE=CCS", "PACBIO\tDS:READTYPE=SUBREAD"],
            "--model-type=PACBIO",
            None,
        ),
        (["PACBIO\tDS:READTYPE=CCS", "PACBIO\tDS:READTYPE=SUBREAD"], "--wes", None),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], None, "Illumina"),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], None, "PacBio"),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], "--pacbio", "Illumina"),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], "--pacbio", "PacBio"),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], "--model-type=PACBIO", "Illumina"),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], "--model-type=PACBIO", "PacBio"),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], "--wes", "Illumina"),
        (["ILLUMINA", "\tDS:READTYPE=SUBREAD"], "--wes", "PacBio"),
    ],
)
def test_3060_nothing_overrides_clr_read_groups(
    dv, monkeypatch, groups, option, override
):
    monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    header = "\n".join(
        f"@RG\tID:rg{i or ''}\tSM:S\tPL:{group}".replace("\tPL:\t", "\t")
        for i, group in enumerate(groups)
    )
    dv.sample = other_sample(dv, header)
    if override:
        fast_run_wgsextract(
            "library", "facts", "set", "--input", dv.sample.bam, "--platform", override
        )  # fmt: skip
    refusal = "READTYPE=SUBREAD.*no model for CLR"
    with pytest.raises(WGSExtractError, match=refusal):
        call(dv, *([option] if option else []))
    assert dv.docker.runs() == []

    name, _, value = (option or "").removeprefix("--").partition("=")
    params = VcfDeepvariantParams(
        input=Path(dv.sample.bam),
        **({name.replace("-", "_"): value or True} if option else {}),
    )
    # contract: `tools ready` and the reference-free early checks refuse too.
    for ref in (dv.sample.ref, None):
        (item,) = [
            i for i in deepvariant_items(params, ref) if i.status == INCOMPATIBLE
        ]
        assert "no model for CLR" in item.detail
    with pytest.raises(WGSExtractError, match=refusal):
        deepvariant._gpu_model(params)


@pytest.mark.parametrize("option", [None, "--pacbio"])
def test_3060_an_illumina_override_does_not_hide_clr_reads(dv, monkeypatch, option):
    monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    dv.sample = other_sample(dv, CLR)
    fast_run_wgsextract(
        "library", "facts", "set", "--input", dv.sample.bam, "--platform", "Illumina"
    )
    with pytest.raises(WGSExtractError, match="no model for CLR"):
        call(dv, *([option] if option else []))
    assert dv.docker.runs() == []


def test_3060_pacbio_checkpoint_skips_installed_native_build(linux_native):
    dv = linux_native
    dv.sample = other_sample(dv, HIFI)
    model = dv.tmp / "pb.ckpt"
    model.with_suffix(".ckpt.index").write_text("weights", encoding="utf-8")
    # A custom checkpoint selects Google's runner, even with native installed.
    params = VcfDeepvariantParams(input=Path(dv.sample.bam), checkpoint=model)
    (backend,) = [
        item
        for item in deepvariant_items(params, dv.sample.ref)
        if item.kind == "backend"
    ]
    assert (backend.name, backend.status, backend.evidence["model_type"]) == (
        "Google's DeepVariant image",
        RUNNABLE,
        "PACBIO",
    )
    call(dv, "--checkpoint", str(model))
    (plan,) = dv.deepvariant.runs("run_deepvariant")
    assert (plan["opts"]["model_type"], plan["opts"]["customized_model"]) == (
        "PACBIO",
        str(model),
    )
    assert dv.deepvariant.runs("wgse-deepvariant run") == []


def test_a_busy_gpu_stops_wgse_deepvariant_before_call_variants_719(linux_native):
    set_gpus(linux_native.gpus, (24_576, 24_576 - 2_048))
    with pytest.raises(WGSExtractError, match="free memory on GPU 0"):
        call(linux_native, "--gpu")
    assert linux_native.deepvariant.stages() == ["make_examples"]

    set_gpus(linux_native.gpus, (24_576, 0))
    rerun(linux_native, "--gpu")
    assert linux_native.deepvariant.stages() == [
        "call_variants",
        "postprocess_variants",
    ]


def test_ont_reads_keep_googles_image_and_parabricks_before_0_3_0_739(
    linux_native, monkeypatch, ram
):
    """#739: wgse-deepvariant 0.2.0's ONT make_examples didn't phase reads as
    Google's does, so it leaves ONT reads to Google's image and Parabricks."""
    ram(128 * 10**9)  # above Parabricks' RAM floor
    reads = other_sample(linux_native, ONT)
    call(linux_native, reads=reads.bam)
    assert linux_native.deepvariant.runs("wgse-deepvariant run") == []
    assert {r["image"] for r in linux_native.docker.runs()} == {
        deepvariant.DEFAULT_IMAGE
    }

    host = FakeParabricks(linux_native.tmp / "gpu", parabricks.DEFAULT_IMAGE)
    monkeypatch.setenv("PATH", f"{host.bin}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    call(linux_native, "--gpu", reads=reads.bam, out=linux_native.tmp / "gpu-out")
    (run,) = host.runs()
    # contract: Parabricks calls ONT reads with its ONT mode.
    assert run[0] == "deepvariant" and "ont" in run[1]
    assert linux_native.deepvariant.runs("wgse-deepvariant run") == []


@pytest.mark.parametrize("gpu", [False, True])
def test_ont_reads_call_with_wgse_deepvariant_0_3_0_739(linux_native, gpu):
    """#739: from 0.3.0 wgse-deepvariant calls ONT reads as Google's image
    does, on the CPU and, with --gpu, on CUDA instead of Parabricks."""
    linux_native.deepvariant.set_native_version("0.3.0")
    reads = other_sample(linux_native, ONT)
    call(linux_native, *(["--gpu"] if gpu else []), reads=reads.bam)
    assert linux_native.docker.runs() == []
    (run,) = linux_native.deepvariant.runs("wgse-deepvariant run")
    # contract: the ONT_R104 model, with its own checked weights.
    assert run["opts"]["model_type"] == "ONT_R104"
    assert run["opts"]["checkpoint"] == str(linux_native.weights / "ont_r104.dvw")
    assert native_inference(linux_native)["inference_backend"] == (
        "cuda" if gpu else "cpu"
    )
    assert visible(linux_native.out) == [
        "s_snp.indel.deepvariant.vcf.gz",
        "s_snp.indel.deepvariant.vcf.gz.tbi",
    ]


def test_ont_reads_need_the_ont_r104_weights_739(linux_native):
    """#739: a weights folder from before 0.3.0 has only the WGS model's."""
    linux_native.deepvariant.set_native_version("0.3.0")
    shutil.rmtree(linux_native.weights / "ont_r104_small_weights")
    reads = other_sample(linux_native, ONT)
    with pytest.raises(WGSExtractError, match="ont_r104_small_weights.* is missing"):
        call(linux_native, reads=reads.bam)
    assert linux_native.deepvariant.stages() == []


def test_linux_leaves_other_models_to_googles_image_719(linux_native):
    call(linux_native, "--wes")
    assert linux_native.deepvariant.runs("wgse-deepvariant run") == []
    assert {r["image"] for r in linux_native.docker.runs()} == {
        deepvariant.DEFAULT_IMAGE
    }


@pytest.mark.parametrize(
    ("problem", "message"),
    [("cpu build", "CPU-only build"), ("no gpu", "no NVIDIA GPU")],
)
def test_gpu_without_cuda_stops_before_make_examples_719(
    linux_native, problem, message
):
    """#733 review: a CPU-only package or a missing driver was found only at
    call_variants, after make_examples had run."""
    if problem == "cpu build":
        linux_native.deepvariant.set_native_version("0.2.0", "CPU only")
    else:
        set_gpus(linux_native.gpus, error="couldn't communicate with the NVIDIA driver")
    with pytest.raises(WGSExtractError, match=message):
        call(linux_native, "--gpu")
    assert linux_native.deepvariant.stages() == []
    # A plan needs no GPU.
    call(linux_native, "--gpu", "--dry-run")


def test_resumed_cpu_inference_uses_this_runs_threads_719(linux_native):
    """#733 review: a resumed run kept its first run's shard count, and
    CPU inference took that many threads instead of this run's."""
    linux_native.deepvariant.fail("call_variants")
    with pytest.raises(WGSExtractError, match="resume"):
        call(linux_native, threads="4")
    rerun(linux_native, threads="2")
    assert native_inference(linux_native)["cpu_threads"] == "2"


def test_an_old_build_doesnt_stop_ont_reads_using_googles_image_719(linux_native):
    """#733 review: the build was checked as if for WGS before the reads
    chose ONT_R104, which it doesn't call."""
    linux_native.deepvariant.set_native_version("0.1.0")
    reads = other_sample(linux_native, ONT)
    call(linux_native, reads=reads.bam)
    assert {r["image"] for r in linux_native.docker.runs()} == {
        deepvariant.DEFAULT_IMAGE
    }


def test_linux_without_weights_set_keeps_googles_image_719(linux_native, monkeypatch):
    """#733 review: an installed build without deepvariant_weights stopped
    runs that Google's image (and Parabricks) used to make."""
    monkeypatch.setitem(deepvariant.settings, "deepvariant_weights", None)
    call(linux_native)
    assert linux_native.deepvariant.runs("wgse-deepvariant run") == []
    assert {r["image"] for r in linux_native.docker.runs()} == {
        deepvariant.DEFAULT_IMAGE
    }


@pytest.fixture
def arm64_native(linux_native, arm64):
    """Linux ARM64 with the CPU-only wgse-deepvariant on PATH, its weights, and
    the native Docker image too."""
    arm64.deepvariant.set_native_version("0.4.2", "CPU only")
    return arm64


def _backend(dv, **options):
    params = VcfDeepvariantParams(input=Path(dv.sample.bam), **options)
    items = deepvariant_items(params, dv.sample.ref)
    (backend,) = [item for item in items if item.kind == "backend"]
    return backend


def test_3021_linux_arm64_prefers_the_installed_native_build(arm64_native):
    dv = arm64_native
    call(dv, "--reference-evidence", "gvcf")
    assert dv.docker.runs() == []
    assert dv.deepvariant.stages() == STAGES
    inference = native_inference(dv)
    assert (inference["inference_backend"], inference["cpu_threads"]) == ("cpu", "4")
    assert vcf_calls(dv.out / "s_snp.indel.deepvariant.vcf.gz") == dv.sample.calls
    backend = _backend(dv)
    assert (backend.name, backend.status, backend.version) == (
        "wgse-deepvariant",
        RUNNABLE,
        "0.4.2",
    )


@pytest.mark.parametrize("reason", ["off", "no weights", "not installed"])
def test_3021_linux_arm64_falls_back_to_the_image(arm64_native, monkeypatch, reason):
    dv = arm64_native
    if reason == "off":
        monkeypatch.setitem(deepvariant.settings, "deepvariant_native", "off")
    elif reason == "no weights":
        monkeypatch.setitem(deepvariant.settings, "deepvariant_weights", None)
    else:
        for tool in dv.deepvariant.native_bin.iterdir():
            tool.unlink()
        clear_tool_caches()
    call(dv)
    assert dv.deepvariant.runs("wgse-deepvariant run") == []
    assert {r["image"] for r in dv.docker.runs()} == {deepvariant.DEFAULT_ARM64_IMAGE}
    assert _backend(dv).name == "DeepVariant native ARM64 image"


def test_3021_linux_arm64_refuses_an_older_native_build(arm64_native):
    arm64_native.deepvariant.set_native_version("0.4.1", "CPU only")
    with pytest.raises(WGSExtractError, match="0.4.1 is too old; 0.4.2") as error:
        call(arm64_native)
    assert "README.md#linux-arm64-cpu-package" in str(error.value)
    assert "pixi install -e deepvariant" not in str(error.value)
    assert arm64_native.deepvariant.stages() == []
    assert arm64_native.docker.runs() == []


@pytest.mark.parametrize(
    "options",
    [["--model-type", "ONT_R104"], ["--wes"], ["--checkpoint", "custom.ckpt"]],
    ids=["ont", "wes", "checkpoint"],
)
def test_3021_linux_arm64_native_build_adds_no_models(arm64_native, options):
    with pytest.raises(WGSExtractError, match="not qualified on ARM64"):
        call(arm64_native, *options)
    assert arm64_native.deepvariant.stages() == []
    assert arm64_native.docker.runs() == []


def test_linux_refuses_the_apple_silicon_only_wgse_deepvariant_719(linux_native):
    linux_native.deepvariant.set_native_version("0.1.0")
    with pytest.raises(WGSExtractError, match="0.1.0 is too old"):
        call(linux_native)
    assert linux_native.deepvariant.stages() == []


def test_rosetta_python_still_refuses_googles_amd64_image(rosetta, monkeypatch):
    monkeypatch.setitem(
        deepvariant.settings, "deepvariant_image", deepvariant.DEFAULT_IMAGE
    )
    with pytest.raises(WGSExtractError, match="is linux/amd64.*AVX"):
        call(rosetta)
    assert rosetta.docker.runs() == []


def test_rosetta_python_runs_the_native_arm64_image(rosetta):
    rosetta.docker.add_image(deepvariant.DEFAULT_ARM64_IMAGE, platform="linux/arm64")
    call(rosetta)
    assert {r["image"] for r in rosetta.docker.runs()} == {
        deepvariant.DEFAULT_ARM64_IMAGE
    }


def test_an_amd64_image_on_an_arm64_engine_is_refused_whatever_the_host_says(dv):
    """The engine/image pair is checked on the x86-64 path too (#665)."""
    dv.docker.set(arch="aarch64")
    with pytest.raises(WGSExtractError, match="is linux/amd64.*AVX"):
        call(dv)
    assert dv.docker.runs() == []


def test_intel_mac_runs_googles_image(dv, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    _mac_sysctl(dv, "0")
    call(dv)
    assert {r["image"] for r in dv.docker.runs()} == {deepvariant.DEFAULT_IMAGE}


@pytest.mark.parametrize(
    ("engine", "image", "message"),
    [
        ("x86_64", "linux/arm64", "native ARM64 Docker engine"),
        ("aarch64", "linux/amd64", "is linux/amd64.*AVX"),
        ("aarch64", "", "must be linux/arm64"),
    ],
)
def test_arm_refuses_emulation_before_reading_input(arm64, engine, image, message):
    arm64.docker.set(arch=engine)
    arm64.docker.add_image(deepvariant.DEFAULT_ARM64_IMAGE, platform=image)
    with pytest.raises(WGSExtractError, match=message):
        call(arm64, reads=arm64.tmp / "missing.bam")
    assert arm64.docker.runs() == []


@pytest.fixture
def _native_launch_timings(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Correlate slow launches with the remote supervisor's monotonic trace."""
    start = time.monotonic()
    launches: list[str] = []
    item = request.node
    assert isinstance(item, pytest.Item)
    init = subprocess.Popen.__init__

    def timed_init(
        process: subprocess.Popen[Any], args: Any, *a: Any, **kw: Any
    ) -> None:
        executable = args[0] if isinstance(args, (list, tuple)) else args
        name = Path(os.fsdecode(executable)).name
        before = time.monotonic()
        try:
            init(process, args, *a, **kw)
        finally:
            line = f"{before:.6f} {name} launch {time.monotonic() - before:.6f}s"
            launches.append(line)
            item.add_report_section("call", "process launch", line)

    monkeypatch.setattr(subprocess.Popen, "__init__", timed_init)
    yield
    elapsed = time.monotonic() - start
    if elapsed >= 5:
        item.warn(
            pytest.PytestWarning(
                f"Native image test took {elapsed:.3f}s from {start:.6f}:\n"
                + "\n".join(launches)
            )
        )


def test_arm_runs_the_native_image_past_its_entrypoint_and_local_launchers(
    _native_launch_timings, arm64, monkeypatch
):
    """Community ARM images' entrypoints auto-select INT8/BF16 models, and a
    run_deepvariant on PATH isn't audited: each stage runs its own binary in
    the local image, staged reads included."""
    monkeypatch.setenv(
        "PATH", f"{arm64.deepvariant.bin}{os.pathsep}{os.environ['PATH']}"
    )
    monkeypatch.setitem(
        deepvariant.settings, "deepvariant_image", "local/native@sha256:abc"
    )
    arm64.docker.add_image("local/native@sha256:abc", platform="linux/arm64")
    clear_tool_caches()
    call(arm64, "-r", "chr1:600-700 chr1:2000-2100", reads=as_cram(arm64.sample, "3.1"))

    plan, *stages = arm64.docker.runs()
    assert {r["image"] for r in [plan, *stages]} == {"local/native@sha256:abc"}
    # contract: never pull, and bypass the image's entrypoint.
    assert {r["pull"] for r in [plan, *stages]} == {"--pull=never"}
    assert plan["entrypoint"] == "/opt/deepvariant/bin/run_deepvariant"
    assert [s["entrypoint"] for s in stages] == ["/bin/bash"] * 3
    (examples,) = arm64.deepvariant.runs("make_examples")
    assert Path(examples["reads"]).name == "reads.cram"
    assert examples["tmpdir"] == str(arm64.out / deepvariant.WORK_DIRECTORY / ".tmp")
    assert visible(arm64.out) == [
        "v3.1_snp.indel.deepvariant.vcf.gz",
        "v3.1_snp.indel.deepvariant.vcf.gz.tbi",
    ]


@pytest.mark.parametrize(
    "selection",
    [
        *(["--model-type", m] for m in
          ("ULTIMA", "WES", "PACBIO", "ONT_R104", "HYBRID_PACBIO_ILLUMINA")),
        ["--pacbio"],
        ["--wes"],
        ["--ont"],
        ["--checkpoint", "custom/model.ckpt"],
    ],
)  # fmt: skip
def test_arm_unqualified_models_fail_before_docker_or_input_work(arm64, selection):
    with pytest.raises(WGSExtractError, match="not qualified.*only the default WGS"):
        call(arm64, *selection, reads=arm64.tmp / "missing.bam")
    assert arm64.docker.runs(None) == []


@pytest.mark.parametrize(("model", "reads"), [("ONT_R104", (ONT,)), ("ULTIMA", ULTIMA)])
def test_arm_detected_non_wgs_reads_are_refused(arm64, model, reads):
    sample = other_sample(arm64, *reads[:1], tags="".join(reads[1:]))
    with pytest.raises(WGSExtractError, match=f"{model}.*not qualified"):
        call(arm64, reads=sample.bam)
    assert arm64.docker.runs() == []


def test_arm_missing_native_image_gives_build_instructions(arm64):
    arm64.docker.set(images={})
    with pytest.raises(
        WGSExtractError, match="packaging/deepvariant-arm64/build.sh"
    ) as error:
        call(arm64)
    assert "docker pull" not in str(error.value)


def test_arm_run_reports_the_deepvariant_preflight(arm64, caplog):
    with caplog.at_level("INFO"):
        call(arm64)
    assert "Preflight deepvariant" in caplog.text
    assert "DeepVariant WGS uses sequential stages" in caplog.text
    assert "postprocess_variants: 4 workers" in caplog.text


@pytest.mark.parametrize("cram", [False, True], ids=["bam", "cram"])
def test_1120_native_region_works_in_an_output_folder_with_spaces(
    linux_native, monkeypatch, cram
):
    """wgse-deepvariant splits --regions on spaces, its BED's folder included."""
    sample = linux_native.sample
    monkeypatch.chdir(Path(sample.ref).parent)
    sample.ref = Path(sample.ref).name  # the run changes folder
    linux_native.out = linux_native.tmp / "my results"
    reads = Path(sample.cram if cram else sample.bam).name
    call(linux_native, "--region", "chr1:900-1600", reads=reads, threads="2")
    assert (
        vcf_calls(linux_native.out / "s_snp.indel.deepvariant.vcf.gz") == sample.calls
    )
    assert not (linux_native.out / deepvariant.WORK_DIRECTORY).exists()


HIFI = "@RG\tID:rg\tSM:S\tPL:PACBIO\tDS:READTYPE=CCS"
CLR = "@RG\tID:rg\tSM:S\tPL:PACBIO\tDS:READTYPE=SUBREAD"


@pytest.mark.parametrize("host", ["linux_native", "mac_native"])
@pytest.mark.parametrize("reads", [HIFI, CLR], ids=["hifi", "clr"])
def test_1120_native_build_refuses_detected_pacbio_reads(request, host, reads):
    """Without a model option, PacBio reads got the short-read WGS model."""
    dv = request.getfixturevalue(host)
    sample = other_sample(dv, reads)
    with pytest.raises(WGSExtractError, match="PacBio.*short-read"):
        call(dv, reads=sample.bam)
    assert dv.deepvariant.stages() == []
    assert not (dv.out / deepvariant.WORK_DIRECTORY).exists()


def test_1120_ready_reports_detected_pacbio_reads(linux_native):
    sample = other_sample(linux_native, HIFI)
    items = deepvariant_items(
        VcfDeepvariantParams(input=Path(sample.bam)), str(sample.ref)
    )
    refused = [item for item in items if item.status == INCOMPATIBLE]
    assert [item.name for item in refused] == ["reads' platform"]
    assert "PacBio" in refused[0].detail


@pytest.mark.parametrize(
    ("version", "allowance"),
    [
        ("0.4.1", "~5 more bytes per called base"),
        ("0.4.2", "0.5 extra bytes per called base"),
    ],
)
def test_native_gvcf_preflight_uses_installed_version_3021(
    linux_native, caplog, version, allowance
):
    linux_native.deepvariant.set_native_version(version)
    with caplog.at_level("INFO"):
        call(linux_native, "--reference-evidence", "gvcf")
    assert allowance in caplog.text


def test_dry_run_keeps_active_native_region_bed(mac_native):
    work = mac_native.out / deepvariant.WORK_DIRECTORY
    active = work / "regions" / "active.bed"
    active.parent.mkdir(parents=True)
    active.write_text("chr1\t899\t1100\n")
    call(mac_native, "--dry-run", "-r", "chr1:900-1100")
    assert active.read_text() == "chr1\t899\t1100\n"


@pytest.mark.parametrize(
    "folder", ["plain", "with spaces", "o'brien"], ids=["plain", "spaces", "apostrophe"]
)
def test_native_regional_dry_run_keeps_step_keys(mac_native, tmp_path, capsys, folder):
    mac_native.out = tmp_path / folder
    call(mac_native, "-r", "chr1:900-1100")
    capsys.readouterr()
    rerun(mac_native, "--dry-run", "-r", "chr1:900-1100")
    assert mac_native.deepvariant.stages() == []
    assert re.search(r"postprocess_variants\s+skip", capsys.readouterr().out)
    assert not (mac_native.out / deepvariant.WORK_DIRECTORY).exists()


def test_native_regional_dry_run_removes_empty_work_directory(mac_native):
    call(mac_native, "--dry-run", "-r", "chr1:900-1100")
    assert not (mac_native.out / deepvariant.WORK_DIRECTORY).exists()
