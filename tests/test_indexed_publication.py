"""A failed rerun must preserve a readable VCF and the index for those bytes."""

import errno
import json
import os
import shutil
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools, snp_sample, vcf_body
from tests.session_probe_cache import install_session_probe_cache
from tests.test_parabricks import gpu as gpu
from tests.test_parabricks import parabricks_x86 as parabricks_x86
from tests.test_vep_run import _vcf, ensembl_test_cache
from tests.test_vep_run import fake_vep as fake_vep
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_bytes
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import containers, parabricks, process_registry, utils
from wgsextract_cli.core.atomic_output import output_publication_scope, publication_lock
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.resource_estimates import GpuMemory
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.vcf_output import publish_called_vcf

pytestmark = [
    needs_tools("samtools", "bcftools", "bgzip", "tabix"),
    pytest.mark.skipif(
        os.name == "nt", reason="Ensembl VEP and Parabricks fixtures require POSIX"
    ),
    pytest.mark.usefixtures("reuse_tool_versions"),
]


@pytest.fixture(autouse=True)
def _fast_publication_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    real_terminate = process_registry.terminate_trees

    def _safe_terminate_trees(processes: Sequence[Any]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(containers, "terminate_trees", _safe_terminate_trees)
    install_fast_htslib_queries(monkeypatch)
    install_session_probe_cache(monkeypatch, tmp_path_factory)


def _seed_initial_output(
    tmp_path_factory: pytest.TempPathFactory,
    engine: str,
    region: str,
) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "indexed-pub-r41")
    seed = cache_dir / engine
    complete = seed / "complete"
    if complete.is_file():
        return seed
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(seed) + ".lock"):
        if complete.is_file():
            return seed
        staging = cache_dir / f"{engine}.{os.getpid()}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            out = staging / "out"
            if engine == "vep":
                source = Path(_vcf(staging / "sample.vcf.gz"))
                cache = ensembl_test_cache(staging / "cache")
                api.annotate.vep(
                    api.AnnotateVepParams(
                        input=source,
                        outdir=out,
                        vep_cache=cache,
                        vep_assembly="GRCh38",
                        engine="ensembl",
                        force=True,
                        threads=1,
                    )
                )
                final = out / "sample_vep.vcf.gz"
            else:
                sample_dir = staging / "sample"
                sample_dir.mkdir()
                sample = snp_sample(sample_dir)
                real_gpu_memory = parabricks.gpu_memory
                probed_gpus: list[tuple[GpuMemory, ...]] = []

                def _capture_gpu_memory() -> tuple[GpuMemory, ...]:
                    if not probed_gpus:
                        probed_gpus.append(real_gpu_memory())
                    return probed_gpus[0]

                with pytest.MonkeyPatch.context() as mp:
                    mp.setattr(parabricks, "gpu_memory", _capture_gpu_memory)
                    api.call.small(
                        api.CallSmallParams(
                            caller="deepvariant",
                            input=sample.bam,
                            ref=sample.ref,
                            outdir=out,
                            gpu=True,
                            threads=1,
                            region=region,
                            reference_evidence="gvcf",
                        )
                    )
                gpus = probed_gpus[0] if probed_gpus else real_gpu_memory()
                final = out / "s_snp.indel.deepvariant.vcf.gz"
                (staging / "gpus.json").write_text(
                    json.dumps([asdict(g) for g in gpus]),
                    encoding="utf-8",
                )
            expected = run_command(
                ["bcftools", "query", "-r", region, "-f", "%CHROM:%POS:%ALT\n", final],
                capture_output=True,
            ).stdout
            (staging / "expected.txt").write_text(expected, encoding="utf-8")
            (staging / "complete").touch()
            if seed.exists():
                shutil.rmtree(seed)
            staging.rename(seed)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return seed


@pytest.mark.parametrize(
    ("engine", "component", "interrupted"),
    [
        # Both engines share the indexed publication transaction. Cover each
        # component and failure kind with each engine, and both kinds per component.
        pytest.param("vep", "vcf", False, id="disk-full-vcf-vep"),
        pytest.param("vep", "index", True, id="interrupted-index-vep"),
        pytest.param("parabricks", "vcf", True, id="interrupted-vcf-parabricks"),
        pytest.param("parabricks", "index", False, id="disk-full-index-parabricks"),
    ],
)
def test_1093_failed_cross_volume_rerun_preserves_the_previous_indexed_vcf(
    tmp_path, tmp_path_factory, monkeypatch, request, engine, component, interrupted
):
    scratch, output = tmp_path / "scratch", tmp_path / "out"
    scratch.mkdir()
    monkeypatch.setitem(settings, "temp_directory", str(scratch))
    if engine == "vep":
        request.getfixturevalue("fake_vep")
        region = "1:1-100"
        seed = _seed_initial_output(tmp_path_factory, engine, region)
        source = tmp_path / "sample.vcf.gz"
        shutil.copy2(seed / "sample.vcf.gz", source)
        shutil.copy2(seed / "sample.vcf.gz.tbi", Path(f"{source}.tbi"))
        cache = ensembl_test_cache(tmp_path / "cache")
        params = api.AnnotateVepParams(
            input=source, outdir=output, vep_cache=cache, vep_assembly="GRCh38",
            engine="ensembl", force=True, threads=1,
        )  # fmt: skip
        command = api.annotate.vep
        final = output / "sample_vep.vcf.gz"
    else:
        request.getfixturevalue("gpu")
        region = "chr1:1000-1100"
        seed = _seed_initial_output(tmp_path_factory, engine, region)
        for name in ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai"):
            shutil.copy2(seed / "sample" / name, tmp_path / name)
        cached_gpus = tuple(
            GpuMemory(**entry)
            for entry in json.loads((seed / "gpus.json").read_text(encoding="utf-8"))
        )
        # Seed run already exercised real verify_parabricks() and gpu_memory() on
        # the identical FakeParabricks host; skip repeating those subprocess probes
        # on the failure-injected rerun.
        monkeypatch.setattr(parabricks, "verify_parabricks", lambda: None)
        monkeypatch.setattr(parabricks, "gpu_memory", lambda: cached_gpus)
        params = api.CallSmallParams(caller="deepvariant",
            input=str(tmp_path / "s.bam"), ref=str(tmp_path / "ref.fa"), outdir=output,
            gpu=True, threads=1, region=region, reference_evidence="gvcf",
        )  # fmt: skip
        command = api.call.small
        final = output / "s_snp.indel.deepvariant.vcf.gz"
    shutil.copytree(seed / "out", output, dirs_exist_ok=True)
    index = Path(str(final) + ".tbi")
    files = [final, index]
    if engine == "parabricks":
        files += [
            output / "s_snp.indel.deepvariant.g.vcf.gz",
            output / "s_snp.indel.deepvariant.g.vcf.gz.tbi",
        ]
    before = [file.read_bytes() for file in files]
    expected = (seed / "expected.txt").read_text(encoding="utf-8")
    assert expected.strip()
    if engine == "vep":
        _vcf(source, "2\t900\t.\tA\tT\t50\tPASS\t.\tGT\t0/1\n")
    else:
        params = replace(params, region="chr1:2000-2100")
    real_replace = os.replace
    selected_output = index if component == "index" else final
    injected = False

    def fail():
        nonlocal injected
        injected = True
        if interrupted:
            raise KeyboardInterrupt
        raise OSError(errno.ENOSPC, "disk full")

    def cross_volume(source_path, destination):
        source_path, destination = Path(source_path), Path(destination)
        if source_path.is_relative_to(scratch) and not destination.is_relative_to(
            scratch
        ):
            raise OSError(errno.EXDEV, "separate temporary volume")
        # #1125 stages VEP output on the destination volume instead of copying
        # it from scratch. Like Parabricks, fail the destination-local final
        # rename, after the old callset has been backed up.
        if destination == selected_output and (
            source_path.name == destination.name
            or engine == "vep"
            and source_path.name.endswith(
                ".partial.vcf.gz.tbi" if component == "index" else ".partial.vcf.gz"
            )
        ):
            fail()
        real_replace(source_path, destination)

    monkeypatch.setattr(os, "replace", cross_volume)
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            command(params, check=False)
    else:
        result = command(params, check=False)
        assert result.status == "failed"
    assert injected
    assert [file.read_bytes() for file in files] == before
    assert (
        run_command(
            ["bcftools", "query", "-r", region, "-f", "%CHROM:%POS:%ALT\n", final],
            capture_output=True,
        ).stdout
        == expected
    )
    assert not list(output.glob("*.partial*"))
    assert not [
        path
        for path in output.iterdir()
        if path.name.startswith(".") and not path.match(".wgse_publish-*.guard")
    ]
    assert list(scratch.iterdir()) == []


def _lowercase_vcf(path):
    path.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\ta\tc\t.\tPASS\t.\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def test_1654_caller_publication_lock_lasts_until_invocation_exits(tmp_path):
    import fcntl

    source = _lowercase_vcf(tmp_path / "input.vcf")
    final = tmp_path / "calls.vcf.gz"
    with output_publication_scope():
        publish_called_vcf(str(final), source=str(source))
        (guard,) = tmp_path.glob(".wgse_publish-*.guard")
        with guard.open("rb") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert not guard.exists()
    with publication_lock(final, timeout=0):
        assert guard.exists()
    assert not guard.exists()


def test_1654_hardlinked_vcf_sibling_keeps_its_shared_index(tmp_path):
    source = _lowercase_vcf(tmp_path / "input.vcf")
    final = tmp_path / "calls.vcf.gz"
    fast_bgzip_bytes(final, source.read_bytes())
    sibling = final.with_suffix(".bgz")
    os.link(final, sibling)
    run_command(["tabix", "-C", "-p", "vcf", final])
    short = Path(f"{final}.csi").rename(final.with_suffix(".csi"))
    before = short.read_bytes()

    with pytest.raises(WGSExtractError, match=r"calls\.vcf\.bgz shares .*\.csi"):
        publish_called_vcf(str(final), source=str(source))

    assert short.read_bytes() == before
    query = run_command(["tabix", sibling, "chr1:10-10"], capture_output=True)
    assert query.stdout.encode() == vcf_body(final)
    assert "\ta\tc\t" in query.stdout
