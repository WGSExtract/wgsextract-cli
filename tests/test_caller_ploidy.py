"""Sex-PAR regression: real fixture alignments, only expensive callers faked."""

import gzip
import os
import platform
import random
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.fake_tool_launchers import require_bare_name_fakes
from tests.fakes.deepvariant import FakeDeepVariant
from tests.fakes.docker import FakeDocker
from tests.fakes.in_process_callers import (
    _build_process,
    install_in_process_caller_fakes,
)
from tests.fakes.in_process_dv import enable_in_process_dv, uses_in_process_dv
from tests.htslib_helpers import (
    needs_htslib,
    sam_to_bam,
    t2t_stand_in,
    write_fasta,
)
from tests.test_clair3 import fake_clair3 as fake_clair3
from tests.test_clair3 import make_model
from tests.test_deepvariant import (
    CORE_TOOLS,
    GIB,
    _require_core_tools,
)
from tests.test_deepvariant import apple as apple
from tests.test_deepvariant import linux_x86 as linux_x86
from tests.test_deepvariant import mac_native as mac_native
from tests.test_gatk_scatter import gatk as gatk
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.vcf_pipeline_helpers import read_vcf_gt, read_vcf_rows
from wgsextract_cli import api
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.core import containers, process_registry
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.constants import REFERENCE_MODELS
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.core.sample_workspace import SampleWorkspace

pytestmark = needs_htslib

_REAL_SUBPROCESS_RUN = subprocess.run
_PLOIDY_QUERY_CACHE: dict[tuple[str, tuple[int, ...], str], tuple[int, str, str]] = {}


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def _install_ploidy_query_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cache read-only ``bcftools call --ploidy <alias>?`` probes at spawn."""
    current_spawn = process_registry.ProcessRegistry.spawn

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[str],
        **kwargs: Any,
    ) -> subprocess.Popen[Any]:
        cmd = [str(part) for part in command]
        if (
            len(cmd) == 4
            and Path(cmd[0]).name == "bcftools"
            and cmd[1:3] == ["call", "--ploidy"]
            and cmd[3].endswith("?")
            and kwargs.get("stdout") == subprocess.PIPE
        ):
            env = cast(Mapping[str, str] | None, kwargs.get("env"))
            path_env = env.get("PATH") if env is not None else None
            found = (
                shutil.which(cmd[0], path=path_env)
                if Path(cmd[0]).name == cmd[0]
                else cmd[0]
            )
            if found and (exe := Path(found)).is_file():
                stamp = file_stamp(exe)
                if stamp is not None:
                    cache_key = (str(exe.resolve()), stamp, cmd[3])
                    cached = _PLOIDY_QUERY_CACHE.get(cache_key)
                    if cached is None:
                        res = _REAL_SUBPROCESS_RUN(
                            [str(exe), *cmd[1:]],
                            capture_output=True,
                            text=True,
                            stdin=subprocess.DEVNULL,
                            check=False,
                        )
                        cached = (res.returncode, res.stdout or "", res.stderr or "")
                        _PLOIDY_QUERY_CACHE[cache_key] = cached
                    return cast(
                        subprocess.Popen[Any],
                        _build_process(cmd, cached[0], cached[1], cached[2], kwargs),
                    )
        return current_spawn(self, key, command, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)


def vcf_calls(vcf: str | Path, region: str | None = None) -> list[tuple[str, ...]]:
    return [
        (row[0], row[1], row[3], row[4], read_vcf_gt(row, 0))
        for row in read_vcf_rows(vcf, region=region)
    ]


@pytest.fixture
def dv(request, tmp_path, monkeypatch, linux_x86, ram):
    """Lightweight FakeDocker + FakeDeepVariant without building unused snp_sample."""
    ram(64 * GIB)
    require_bare_name_fakes()
    _require_core_tools()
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
    clear_tool_caches()
    return SimpleNamespace(
        deepvariant=fake,
        docker=docker,
        out=tmp_path / "out",
        tmp=tmp_path,
    )


@pytest.fixture(autouse=True)
def _cache_tool_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_in_process_caller_fakes(monkeypatch)
    _install_ploidy_query_cache(monkeypatch)


_SEX_PAR_TEMPLATE_CACHE: dict[
    str, tuple[dict[str, bytes], int, dict[str, str], list[str]]
] = {}


@pytest.fixture(params=["hg38", "hg19"])
def sex_par(tmp_path, request):
    build = request.param
    cached = _SEX_PAR_TEMPLATE_CACHE.get(build)
    if cached is not None:
        files, boundary, sequences, rows = cached
        for name, data in files.items():
            (tmp_path / name).write_bytes(data)
        return SimpleNamespace(
            build=build,
            ref=tmp_path / f"{build}.fa",
            bam=tmp_path / "sample.bam",
            root=tmp_path,
            boundary=boundary,
            sequences=dict(sequences),
            rows=list(rows),
        )
    rng = random.Random(850)
    boundary = 9999 if build == "hg38" else 60000
    sequences = {
        chrom: "".join(rng.choice("ACGT") for _ in range(boundary + 2000))
        for chrom in ("chr20", "chrX")
    }
    ref = write_fasta(tmp_path / f"{build}.fa", sequences, assembly=build)
    rows = ["@HD\tVN:1.6\tSO:coordinate", "@RG\tID:r\tSM:sample\tPL:ONT"]
    rows += [f"@SQ\tSN:{chrom}\tLN:{len(seq)}" for chrom, seq in sequences.items()]
    for chrom, positions in (("chr20", [1000]), ("chrX", [boundary, boundary + 1])):
        sample_bases = list(sequences[chrom])
        for pos in positions:
            sample_bases[pos - 1] = "A" if sample_bases[pos - 1] != "A" else "C"
        sample = "".join(sample_bases)
        for pos in positions:
            for i in range(30):
                start = pos - 70 + i
                read = sample[start - 1 : start + 149]
                if i % 2 == 0:
                    if chrom == "chr20":
                        read = sequences[chrom][start - 1 : start + 149]
                    else:
                        bases = list(read)
                        bases[boundary + 1 - start] = sequences[chrom][boundary]
                        read = "".join(bases)
                rows.append(
                    f"{chrom}_{pos}_{i}\t0\t{chrom}\t{start}\t60\t150M\t*\t0\t0"
                    f"\t{read}\t{'I' * 150}\tRG:Z:r"
                )
    bam = sam_to_bam(rows, tmp_path / "sample.bam")
    files = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    _SEX_PAR_TEMPLATE_CACHE[build] = (files, boundary, dict(sequences), list(rows))
    return SimpleNamespace(
        build=build,
        ref=ref,
        bam=Path(bam),
        root=tmp_path,
        boundary=boundary,
        sequences=sequences,
        rows=rows,
    )


def test_1346_clair3_uses_the_validated_build_of_unindexed_gzip(
    sex_par, linux_x86, fake_clair3, monkeypatch
):
    require_bare_name_fakes()
    signature = sequence_signature(
        {name: len(seq) for name, seq in sex_par.sequences.items()}
    )
    monkeypatch.setitem(
        REFERENCE_MODELS, signature, [sex_par.build, "", "catalog.fa.gz"]
    )
    ref = sex_par.root / "unindexed.fa.gz"
    ref.write_bytes(gzip.compress(sex_par.ref.read_bytes()))
    write_fasta(
        ref.with_suffix(""),
        {name: "N" * len(seq) for name, seq in sex_par.sequences.items()},
    )
    bam = sam_to_bam(
        [
            row
            for row in sex_par.rows
            if not row.startswith(("@SQ\tSN:chr20", "chr20_"))
        ],
        sex_par.root / "subset.bam",
    )
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Male")
    out = sex_par.root / "gzip-calls"

    api.call.small(
        api.CallSmallParams(
            caller="clair3",
            input=Path(bam),
            ref=ref,
            outdir=out,
            model=str(make_model(sex_par.root, "custom")),
            region="chrX",
            threads=1,
        )
    )

    assert [
        (row[1], row[-1].replace("|", "/"))
        for row in vcf_calls(out / "subset_snp.indel.clair3.vcf.gz")
    ] == [
        (str(sex_par.boundary), "1"),
        (str(sex_par.boundary + 1), "0/1"),
    ]


@pytest.mark.parametrize(
    ("sex_par", "sex", "bounded"),
    [
        # Both ploidy tables are evaluated regardless of selected sex. Keep
        # every build/sex, build/scope and sex/scope pair for each caller.
        ("hg38", "Male", True),
        ("hg38", "Female", False),
        ("hg19", "Male", False),
        ("hg19", "Female", True),
    ],
    ids=["hg38-male-region", "hg38-female-all", "hg19-male-all", "hg19-female-region"],
    indirect=["sex_par"],
)
@pytest.mark.parametrize("caller", ["gatk", "clair3", "deepvariant"])
def test_sex_par_850_caller_genotypes_preserve_par_and_autosomes(
    sex_par, caller, sex, bounded, request
):
    require_bare_name_fakes()
    run_wgsextract("library", "facts", "set", "--input", str(sex_par.bam), "--sex", sex)
    common = {
        "input": sex_par.bam,
        "ref": sex_par.ref,
        "outdir": sex_par.root / "calls",
        "threads": 1,
        "region": f"chr20:900-1100,chrX:{sex_par.boundary - 200}-{sex_par.boundary + 200}"
        if bounded
        else None,
    }
    if caller == "gatk":
        request.getfixturevalue("gatk")
        result = api.call.small(api.CallSmallParams(caller="gatk", **common))
    elif caller == "clair3":
        request.getfixturevalue("linux_x86")
        request.getfixturevalue("fake_clair3")
        model = make_model(sex_par.root, "custom")
        result = api.call.small(
            api.CallSmallParams(caller="clair3", **common, model=str(model))
        )
    else:
        fake = request.getfixturevalue("dv")
        if bounded:
            common["region"] = str(common["region"]).replace(",", " ")
        result = api.call.small(
            api.CallSmallParams(caller="deepvariant", **common, model_type="WGS")
        )
        plans = fake.deepvariant.runs("run_deepvariant")
        if sex == "Male":
            # contract: only sex-chromosome non-PAR is haploid, never autosomes.
            assert plans[-1]["opts"]["haploid_contigs"] == "chrX"
    assert result.status == "ok", result.error
    observed = [
        (c[0], c[1], c[-1].replace("|", "/"))
        for c in vcf_calls(sex_par.root / "calls" / f"sample_snp.indel.{caller}.vcf.gz")
    ]
    assert observed == [
        ("chr20", "1000", "0/1"),
        (
            "chrX",
            str(sex_par.boundary),
            "1" if sex == "Male" and caller != "deepvariant" else "1/1",
        ),
        ("chrX", str(sex_par.boundary + 1), "0/1"),
    ]
    assert all(".ploidy_" not in str(output.path) for output in result.outputs)


@pytest.fixture(scope="module")
def _unknown_sex_sample(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path]:
    base = tmp_path_factory.getbasetemp()
    shared = base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    root = shared / "_caller_ploidy_shared" / "unknown-sex-2634"
    ready = root / ".ready"
    if not ready.is_file():
        root.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_lock(root.parent / ".unknown-sex-2634.lock", timeout=180):
            if not ready.is_file():
                if root.exists():
                    shutil.rmtree(root)
                root.mkdir(parents=True, exist_ok=True)
                rng = random.Random(2634)
                sequences = {
                    chrom: "".join(rng.choice("ACGT") for _ in range(12000))
                    for chrom in ("chr20", "chrX", "chrY")
                }
                write_fasta(root / "hg38.fa", sequences, assembly="hg38")
                rows = [
                    "@HD\tVN:1.6\tSO:coordinate",
                    "@RG\tID:r\tSM:sample\tPL:ONT",
                ]
                rows += [
                    f"@SQ\tSN:{chrom}\tLN:{len(seq)}"
                    for chrom, seq in sequences.items()
                ]
                for chrom, pos in (("chr20", 1000), ("chrX", 9999), ("chrY", 1000)):
                    seq = sequences[chrom]
                    mutated = (
                        seq[: pos - 1]
                        + ("A" if seq[pos - 1] != "A" else "C")
                        + seq[pos:]
                    )
                    for i in range(30):
                        start = pos - 70 + i
                        rows.append(
                            f"{chrom}_{pos}_{i}\t0\t{chrom}\t{start}\t60\t150M\t*\t0\t0"
                            f"\t{mutated[start - 1 : start + 149]}\t{'I' * 150}\tRG:Z:r"
                        )
                sam_to_bam(rows, root / "sample.bam")
                _atomic_write_text(ready, "ok\n")
    return root / "sample.bam", root / "hg38.fa"


@pytest.mark.parametrize("scope", ["whole-genome", "chrX", "chrY"])
@pytest.mark.parametrize("caller", ["gatk", "clair3", "deepvariant"])
def test_2634_unknown_sex_refuses_sex_dependent_calling(
    tmp_path, _unknown_sex_sample, caller, scope, request
):
    """#2634: DeepVariant, Clair3, and GATK refuse sex-dependent ploidy when
    sample sex is Unknown rather than silently applying female ploidy."""
    require_bare_name_fakes()
    bam, ref = _unknown_sex_sample
    region = None if scope == "whole-genome" else scope
    outdir = tmp_path / "refused"
    common = {
        "input": bam,
        "ref": ref,
        "outdir": outdir,
        "region": region,
        "threads": 1,
    }
    if caller == "gatk":
        request.getfixturevalue("gatk")
        result = api.call.small(
            api.CallSmallParams(caller="gatk", **common), check=False
        )
    elif caller == "clair3":
        request.getfixturevalue("linux_x86")
        request.getfixturevalue("fake_clair3")
        model = make_model(tmp_path, "custom")
        result = api.call.small(
            api.CallSmallParams(caller="clair3", **common, model=str(model)),
            check=False,
        )
    else:
        request.getfixturevalue("dv")
        result = api.call.small(
            api.CallSmallParams(caller="deepvariant", **common, model_type="WGS"),
            check=False,
        )
    assert result.status == "failed"
    assert result.exit_code == 2
    assert result.error is not None
    assert result.error.kind == "usage"
    assert "Unknown sex" in result.error.message
    assert "refusing sex-dependent ploidy" in result.error.message
    assert "library facts set" in result.error.message
    assert "--sex" in result.error.message
    assert "--ploidy" in result.error.message
    assert result.metrics.get("calling_sex") == "Unknown"
    assert not any(w.code == "caller_sex_unknown" for w in result.warnings)
    assert not (outdir / f"sample_snp.indel.{caller}.vcf.gz").exists()


@pytest.mark.parametrize("region_kind", ["autosome", "par"])
@pytest.mark.parametrize("caller", ["gatk", "clair3", "deepvariant"])
def test_2634_unknown_sex_allows_sex_independent_regions(
    sex_par, caller, region_kind, request
):
    """#2634: autosome-only and PAR-only regions where male and female ploidy
    agree still work without requiring sample sex."""
    require_bare_name_fakes()
    if region_kind == "autosome":
        region = "chr20:900-1100"
        expected = [("chr20", "1000", "0/1")]
    else:
        region = f"chrX:{sex_par.boundary + 1}-{sex_par.boundary + 200}"
        expected = [("chrX", str(sex_par.boundary + 1), "0/1")]
    outdir = sex_par.root / "calls"
    common = {
        "input": sex_par.bam,
        "ref": sex_par.ref,
        "outdir": outdir,
        "region": region,
        "threads": 1,
    }
    if caller == "gatk":
        request.getfixturevalue("gatk")
        result = api.call.small(api.CallSmallParams(caller="gatk", **common))
    elif caller == "clair3":
        request.getfixturevalue("linux_x86")
        request.getfixturevalue("fake_clair3")
        model = make_model(sex_par.root, "custom")
        result = api.call.small(
            api.CallSmallParams(caller="clair3", **common, model=str(model))
        )
    else:
        request.getfixturevalue("dv")
        result = api.call.small(
            api.CallSmallParams(caller="deepvariant", **common, model_type="WGS")
        )
    assert result.status == "ok", result.error
    observed = [
        (c[0], c[1], c[-1].replace("|", "/"))
        for c in vcf_calls(outdir / f"sample_snp.indel.{caller}.vcf.gz")
    ]
    assert observed == expected
    assert not any(w.code == "caller_sex_unknown" for w in result.warnings)
    assert SampleWorkspace(sex_par.root).detected("sex", str(sex_par.bam)) is None


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
def test_sex_par_850_gpu_gatk_refuses_unsupported_haploid_policy(
    sex_par, architecture, request, monkeypatch
):
    from wgsextract_cli.api import _platform_support

    if architecture == "x86_64":
        request.getfixturevalue("gatk")
    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    if architecture == "aarch64":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: architecture)
    run_wgsextract(
        "library", "facts", "set", "--input", str(sex_par.bam), "--sex", "Male"
    )
    result = api.call.small(
        api.CallSmallParams(
            caller="gatk",
            input=sex_par.bam,
            ref=sex_par.ref,
            outdir=sex_par.root / "refused",
            region="chrX",
            gpu=True,
            threads=1,
        ),
        check=False,
    )
    assert result.status == "failed"
    expected = "Linux ARM64" if architecture == "aarch64" else "sex/PAR ploidy"
    assert expected in str(result.error)
    assert not (sex_par.root / "refused" / "sample_snp.indel.gatk.vcf.gz").exists()


@pytest.mark.parametrize("version", ["0.1.1", "0.3.1"])
def test_1136_native_deepvariant_refusal_explains_upgrade(sex_par, request, version):
    require_bare_name_fakes()
    native = request.getfixturevalue("mac_native")
    native.deepvariant.set_native_version(version)
    run_wgsextract(
        "library", "facts", "set", "--input", str(sex_par.bam), "--sex", "Male"
    )
    result = api.call.small(
        api.CallSmallParams(
            caller="deepvariant",
            input=sex_par.bam,
            ref=sex_par.ref,
            outdir=sex_par.root / "refused",
            region="chrX",
            model_type="WGS",
            threads=1,
        ),
        check=False,
    )
    assert result.status == "failed"
    assert "does not support this sex/PAR" in str(result.error)
    assert "0.4.0" in str(result.error)
    assert "pixi install -e deepvariant" in str(result.error)
    assert "updated WGS Extract checkout" in str(result.error)
    assert "PATH" in str(result.error)
    assert not (
        sex_par.root / "refused" / "sample_snp.indel.deepvariant.vcf.gz"
    ).exists()


def test_1103_native_policy_reaches_reference_and_calling_stages(sex_par, request):
    require_bare_name_fakes()
    native = request.getfixturevalue("mac_native")
    native.deepvariant.set_native_version("0.4.0")
    run_wgsextract(
        "library", "facts", "set", "--input", str(sex_par.bam), "--sex", "Male"
    )
    result = api.call.small(
        api.CallSmallParams(
            caller="deepvariant",
            input=sex_par.bam,
            ref=sex_par.ref,
            outdir=sex_par.root / "calls",
            region="chrX",
            model_type="WGS",
            threads=1,
        ),
        check=False,
    )
    assert result.status == "ok", result.error
    # contract: recalibration must precede both gVCF GQ binning and GT assignment.
    for stage in ("make_examples", "postprocess_variants"):
        opts = native.deepvariant.runs(f"wgse-deepvariant {stage}")[-1]["opts"]
        assert opts["haploid_contigs"] == "chrX"
        assert Path(opts["par_regions_bed"]).read_text(
            encoding="utf-8"
        ).splitlines() == [f"chrX\t{sex_par.boundary}\t{sex_par.boundary + 2000}"]
    assert (sex_par.root / "calls" / "sample_snp.indel.deepvariant.vcf.gz").is_file()


@pytest.mark.parametrize(
    ("caller", "architecture"),
    [
        ("gatk", "x86_64"),
        ("gatk", "aarch64"),
        ("clair3", None),
        ("deepvariant", None),
    ],
)
def test_sex_par_850_single_sex_custom_table_is_not_silently_diploid(
    sex_par, caller, architecture, request, monkeypatch
):
    require_bare_name_fakes()
    for build in ("hg19", "hg38"):
        (sex_par.root / f"ploidy_{build}.txt").write_text(
            "chr20 1 1000 F 1\n", encoding="utf-8"
        )
    run_wgsextract(
        "library", "facts", "set", "--input", str(sex_par.bam), "--sex", "Male"
    )
    common = {
        "input": sex_par.bam,
        "ref": sex_par.ref,
        "outdir": sex_par.root / "refused",
        "region": "chr20",
        "threads": 1,
    }
    if caller == "gatk":
        if architecture == "x86_64":
            request.getfixturevalue("gatk")
        if architecture == "aarch64":
            monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(platform, "machine", lambda: architecture)
        result = api.call.small(
            api.CallSmallParams(caller="gatk", **common), check=False
        )
    elif caller == "clair3":
        request.getfixturevalue("linux_x86")
        request.getfixturevalue("fake_clair3")
        result = api.call.small(
            api.CallSmallParams(caller="clair3", **common), check=False
        )
    else:
        request.getfixturevalue("dv")
        result = api.call.small(
            api.CallSmallParams(caller="deepvariant", **common, model_type="WGS"),
            check=False,
        )
    assert result.status == "failed"
    expected = "Linux ARM64" if architecture == "aarch64" else "single-sex"
    assert expected in str(result.error)
    assert not (sex_par.root / "refused" / f"sample_snp.indel.{caller}.vcf.gz").exists()


def test_sex_par_850_dry_run_cannot_rewrite_an_interrupted_runs_policy(
    sex_par, request
):
    require_bare_name_fakes()
    fake = request.getfixturevalue("dv")
    run_wgsextract(
        "library", "facts", "set", "--input", str(sex_par.bam), "--sex", "Male"
    )
    fake.deepvariant.fail("call_variants")
    params = api.CallSmallParams(
        caller="deepvariant",
        input=sex_par.bam,
        ref=sex_par.ref,
        outdir=sex_par.root / "calls",
        region="chrX",
        model_type="WGS",
        threads=1,
    )
    result = api.call.small(params, check=False)
    assert result.status == "failed"
    # contract: the PAR BED recorded by a caller must remain its original policy.
    original = Path(
        fake.deepvariant.runs("run_deepvariant")[-1]["opts"]["par_regions_bed"]
    )
    content = original.read_text(encoding="utf-8")
    from dataclasses import replace

    planned = api.call.small(
        replace(
            params,
            dry_run=True,
            region=f"chrX:{sex_par.boundary - 20}-{sex_par.boundary + 50}",
        )
    )
    assert planned.status == "ok"
    assert original.read_text(encoding="utf-8") == content


@pytest.fixture(scope="module")
def _t2t_sample(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    base = tmp_path_factory.getbasetemp()
    shared = base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    root = shared / "_caller_ploidy_shared" / "t2t-1334"
    ready = root / ".ready"
    if not ready.is_file():
        root.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_lock(root.parent / ".t2t-1334.lock", timeout=180):
            if not ready.is_file():
                if root.exists():
                    shutil.rmtree(root)
                root.mkdir(parents=True, exist_ok=True)
                ref, [bam] = t2t_stand_in(root, "sample")
                _atomic_write_text(ready, f"{ref}\n{bam}\n")
    ref_s, bam_s = ready.read_text(encoding="utf-8").splitlines()[:2]
    return Path(ref_s), Path(bam_s)


@pytest.mark.parametrize("caller", ["gatk", "clair3", "deepvariant"])
def test_1334_t2t_chrx_is_refused_rather_than_given_grch38_pars(
    tmp_path, _t2t_sample, caller, request
):
    """#1334: T2T's PARs aren't GRCh38's, so sex-aware calling of its chrX
    has no preset to borrow; the refusal names the library file to add."""
    require_bare_name_fakes()
    ref, bam = _t2t_sample
    common = {
        "input": bam,
        "ref": ref,
        "outdir": tmp_path / "out",
        "region": "chrX",
        "threads": 1,
    }
    if caller == "gatk":
        request.getfixturevalue("gatk")
        result = api.call.small(
            api.CallSmallParams(caller="gatk", **common), check=False
        )
    elif caller == "clair3":
        request.getfixturevalue("linux_x86")
        request.getfixturevalue("fake_clair3")
        model = make_model(tmp_path, "custom")
        result = api.call.small(
            api.CallSmallParams(caller="clair3", **common, model=str(model)),
            check=False,
        )
    else:
        request.getfixturevalue("dv")
        result = api.call.small(
            api.CallSmallParams(caller="deepvariant", **common, model_type="WGS"),
            check=False,
        )
    assert result.status == "failed"
    assert "reference build: t2t" in str(result.error)
    assert "ploidy_t2t.txt" in str(result.error)
    assert not (tmp_path / "out" / f"sample_snp.indel.{caller}.vcf.gz").exists()
