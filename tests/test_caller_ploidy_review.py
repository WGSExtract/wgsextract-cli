"""Review regressions for sex aliases, exclusions and policy publication."""

import errno
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fake_tool_launchers import require_bare_name_fakes
from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.fat_volume import exfat_volume as exfat_volume
from tests.htslib_helpers import needs_htslib, sam_to_bam, vcf_calls, write_fasta
from tests.process_memory import module_cache
from tests.test_caller_ploidy import sex_par as sex_par
from tests.test_clair3 import fake_clair3 as fake_clair3
from tests.test_clair3 import make_model
from tests.test_deepvariant import dv as dv
from tests.test_deepvariant import linux_x86 as linux_x86
from tests.test_gatk_scatter import gatk as gatk
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli import api
from wgsextract_cli.commands.vcf.caller_ploidy import PloidyInterval, write_intervals
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = needs_htslib


@pytest.fixture(autouse=True)
def _cache_tool_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_in_process_caller_fakes(monkeypatch)


_SAMPLE_TEMPLATE_CACHE: dict[tuple[tuple[str, ...], str], dict[str, bytes]] = (
    module_cache(__name__)
)


def _sample(folder: Path, names: tuple[str, ...], build: str):
    folder.mkdir()
    key = (names, build)
    cached = _SAMPLE_TEMPLATE_CACHE.get(key)
    if cached is not None:
        for name, data in cached.items():
            (folder / name).write_bytes(data)
        return SimpleNamespace(ref=folder / f"{build}.fa", bam=folder / "s.bam")
    seq = "ACGT" * 750
    ref = write_fasta(folder / f"{build}.fa", dict.fromkeys(names, seq), assembly=build)
    rows = ["@HD\tVN:1.6\tSO:coordinate", "@RG\tID:r\tSM:S\tPL:ONT"]
    rows += [f"@SQ\tSN:{name}\tLN:3000" for name in names]
    sample = seq[:999] + "A" + seq[1000:]
    for chrom in names:
        for i in range(30):
            start = 920 + i
            rows.append(
                f"{chrom}_{i}\t0\t{chrom}\t{start}\t60\t150M\t*\t0\t0"
                f"\t{sample[start - 1 : start + 149]}\t{'I' * 150}\tRG:Z:r"
            )
    bam = sam_to_bam(rows, folder / "s.bam")
    _SAMPLE_TEMPLATE_CACHE[key] = {
        p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()
    }
    return SimpleNamespace(ref=ref, bam=Path(bam))


@pytest.mark.parametrize("caller", ["gatk", "deepvariant", "clair3"])
@pytest.mark.parametrize("case", ["refseq-male", "uppercase-female", "refseq-unknown"])
def test_sex_par_alias_y_exclusion_and_mitochondrial_calls(
    sex_par, caller, case, request
):
    require_bare_name_fakes()
    old = sex_par.ref.stem == "hg19"
    if case == "uppercase-female":
        x, y, mt, sex = "CHRX", "CHRY", "M", "Female"
    else:
        x = "NC_000023.10" if old else "NC_000023.11"
        y = "NC_000024.9" if old else "NC_000024.10"
        mt = "NC_012920.1" if case == "refseq-male" else "chrMT"
        sex = "Male" if case == "refseq-male" else None
    sample = _sample(sex_par.root / "aliases", ("chr20", x, y, mt), sex_par.ref.stem)
    if sex:
        run_wgsextract(
            "library", "facts", "set", "--input", str(sample.bam), "--sex", sex
        )
    out = sex_par.root / "calls with spaces, and commas"
    common = {"input": sample.bam, "ref": sample.ref, "outdir": out, "threads": 1}
    if caller == "gatk":
        request.getfixturevalue("gatk")
        result = api.call.small(
            api.CallSmallParams(caller="gatk", **common), check=False
        )
    elif caller == "clair3":
        request.getfixturevalue("linux_x86")
        request.getfixturevalue("fake_clair3")
        model = make_model(sex_par.root, "custom")
        result = api.call.small(
            api.CallSmallParams(
                caller="clair3",
                **common,
                model=str(model),
                region=",".join(("chr20", x, y, mt)),
            ),
            check=False,
        )
    else:
        request.getfixturevalue("dv")
        result = api.call.small(
            api.CallSmallParams(caller="deepvariant", **common, model_type="WGS"),
            check=False,
        )
    if sex is None:
        assert result.status == "failed"
        assert result.exit_code == 2
        assert result.error is not None
        assert result.error.kind == "usage"
        assert "Unknown sex" in result.error.message
        assert "refusing sex-dependent ploidy" in result.error.message
        assert not any(w.code == "caller_sex_unknown" for w in result.warnings)
        assert not (out / f"s_snp.indel.{caller}.vcf.gz").exists()
        return
    assert result.status == "ok", result.error
    calls = {
        row[0]: row[-1].replace("|", "/")
        for row in vcf_calls(out / f"s_snp.indel.{caller}.vcf.gz")
    }
    haploid = "1/1" if caller == "deepvariant" else "1"
    assert calls["chr20"] == "1/1" and calls[mt] == haploid
    assert calls[x] == (haploid if sex == "Male" else "1/1")
    if sex == "Male":
        assert calls[y] == haploid
    else:
        assert y not in calls


def test_custom_open_bound_is_split_at_its_finite_end(sex_par, request):
    require_bare_name_fakes()
    request.getfixturevalue("gatk")
    (sex_par.root / f"ploidy_{sex_par.ref.stem}.txt").write_text(
        f"chrX * {sex_par.boundary} M 1\n* * * * 2\n", encoding="utf-8"
    )
    run_wgsextract(
        "library", "facts", "set", "--input", str(sex_par.bam), "--sex", "Male"
    )
    out = sex_par.root / "open-bound"
    api.call.small(
        api.CallSmallParams(
            caller="gatk", input=sex_par.bam, ref=sex_par.ref, outdir=out, threads=1
        )
    )
    calls = {row[1]: row[-1] for row in vcf_calls(out / "sample_snp.indel.gatk.vcf.gz")}
    assert calls[str(sex_par.boundary)] == "1"
    assert calls[str(sex_par.boundary + 1)] == "0/1"


def test_installed_neutral_autosomal_table_does_not_infer_sex(sex_par, request):
    require_bare_name_fakes()
    request.getfixturevalue("gatk")
    (sex_par.root / f"ploidy_{sex_par.ref.stem}.txt").write_text(
        "chr20 1 1500 M 2\n* * * M 2\n* * * F 2\n", encoding="utf-8"
    )
    out = sex_par.root / "neutral"
    result = api.call.small(
        api.CallSmallParams(
            caller="gatk",
            input=sex_par.bam,
            ref=sex_par.ref,
            outdir=out,
            region="chr20",
            threads=1,
        )
    )
    assert vcf_calls(out / "sample_snp.indel.gatk.vcf.gz")[0][-1] == "0/1"
    assert not any(w.code == "caller_sex_unknown" for w in result.warnings)
    assert SampleWorkspace(sex_par.root).detected("sex", str(sex_par.bam)) is None


def test_concurrent_policy_publication_never_exposes_partial_beds(tmp_path):
    intervals = [PloidyInterval("chrX", i * 2, i * 2 + 1, 1) for i in range(1000)]

    def publish(_):
        path = Path(write_intervals(tmp_path / "policy.bed", intervals))
        return path.read_bytes()

    with ThreadPoolExecutor(max_workers=4) as pool:
        observed = list(pool.map(publish, range(16)))
    assert all(content == observed[0] for content in observed)
    assert len(observed[0].splitlines()) == 1000
    assert b"\r" not in observed[0]


@pytest.mark.parametrize("volume", ["link-refused", "exfat"])
def test_1241_policy_publishes_once_without_hard_links(
    tmp_path, monkeypatch, request, volume
):
    """#1241: on exFAT, FAT32 and some SMB shares every partitioned GATK,
    Clair3 and DeepVariant call failed with "Operation not supported"
    writing its ploidy policy."""
    if volume == "exfat":
        folder = request.getfixturevalue("exfat_volume")
    else:
        folder = tmp_path

        def no_hard_links(source, destination):
            # OS boundary: link() on a volume without hard links.
            raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP), str(source))

        monkeypatch.setattr(os, "link", no_hard_links)
    intervals = [PloidyInterval("chrX", i * 2, i * 2 + 1, 1) for i in range(1000)]

    def publish(_):
        return Path(write_intervals(folder / "policy.bed", intervals)).read_bytes()

    with ThreadPoolExecutor(max_workers=4) as pool:
        observed = set(pool.map(publish, range(16)))
    assert len(observed) == 1
    assert len(observed.pop().splitlines()) == 1000
    next(folder.glob("policy-*.bed")).write_text("chrX\t0\t1\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="policy input has changed"):
        write_intervals(folder / "policy.bed", intervals)


def test_whole_reference_clair3_ploidy_does_not_add_alt_or_decoy_calls(
    sex_par, request
):
    require_bare_name_fakes()
    request.getfixturevalue("linux_x86")
    request.getfixturevalue("fake_clair3")
    extra = ("chrUn_decoy", "chr1_KI000001v1_alt")
    sequences = {**sex_par.sequences, **dict.fromkeys(extra, "ACGT" * 750)}
    ref = write_fasta(
        sex_par.root / f"scope_{sex_par.ref.stem}.fa",
        sequences,
        assembly=sex_par.ref.stem,
    )
    headers = [row for row in sex_par.rows if row.startswith("@")]
    headers += [f"@SQ\tSN:{name}\tLN:3000" for name in extra]
    rows = headers + [row for row in sex_par.rows if not row.startswith("@")]
    for chrom in extra:
        seq = sequences[chrom]
        mutated = seq[:999] + "A" + seq[1000:]
        for i in range(30):
            start = 920 + i
            rows.append(
                f"{chrom}_{i}\t0\t{chrom}\t{start}\t60\t150M\t*\t0\t0"
                f"\t{mutated[start - 1 : start + 149]}\t{'I' * 150}\tRG:Z:r"
            )
    bam = Path(sam_to_bam(rows, sex_par.root / "with-decoys.bam"))
    run_wgsextract("library", "facts", "set", "--input", str(bam), "--sex", "Male")
    model = make_model(sex_par.root, "custom")
    out = sex_par.root / "no-decoys"
    api.call.small(
        api.CallSmallParams(
            caller="clair3", input=bam, ref=ref, outdir=out, model=str(model), threads=1
        )
    )
    assert {
        row[0] for row in vcf_calls(out / "with-decoys_snp.indel.clair3.vcf.gz")
    } == {"chr20", "chrX"}


def test_whole_genome_cram30_ploidy_preserves_direct_gatk_input(sex_par, request):
    require_bare_name_fakes()
    fake = request.getfixturevalue("gatk")
    fake.set(reads_cram=True, require_cram=True)
    cram = sex_par.root / "compatible.cram"
    run_command(
        [
            "samtools",
            "view",
            "-O",
            "CRAM,version=3.0",
            "-T",
            str(sex_par.ref),
            "-o",
            str(cram),
            str(sex_par.bam),
        ]
    )
    run_command(["samtools", "index", str(cram)])
    run_wgsextract("library", "facts", "set", "--input", str(cram), "--sex", "Male")
    out = sex_par.root / "direct-cram"
    result = api.call.small(
        api.CallSmallParams(
            caller="gatk", input=cram, ref=sex_par.ref, outdir=out, threads=1
        )
    )
    assert result.status == "ok"
    calls = {
        row[1]: row[-1] for row in vcf_calls(out / "compatible_snp.indel.gatk.vcf.gz")
    }
    assert calls[str(sex_par.boundary)] == "1"
    assert calls[str(sex_par.boundary + 1)] == "0/1"
