"""Tests for `workflow run` and `workflow batch`.

The subcommands the pipeline runs as child `wgsextract` processes (info,
lineage, bcftools SNP and indel calling, chain-annotate) need samtools, Haplogrep, Yleaf and
gigabytes of annotation data, so the child interpreter is replaced by a fake
that writes the files each step would write and logs its command line. The
step journal, discovery filter, report and batch handling run for real.
"""

import csv
import json
import os
import re
import shutil
import sys
from contextlib import suppress
from pathlib import Path

import psutil
import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes.analyze_steps import (
    _INFO_HEADERS,
    FakeSteps,
    ids,
    write_vcf,
)
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from wgsextract_cli.commands.workflow import _workflows as wf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM_MD5,
    pinned_sequences,
)
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
needs_bcftools = needs_tools("bcftools", "bgzip", "tabix", "samtools")


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSteps:
    return FakeSteps(tmp_path / "fake-steps", monkeypatch)


def _bam(path: Path, sample: str = "S", *sq: str) -> str:
    if not get_tool_path("samtools"):
        pytest.skip("samtools missing")
    path.parent.mkdir(parents=True, exist_ok=True)
    return sam_to_bam(
        ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:10000", *sq,
         f"@RG\tID:rg\tSM:{sample}"],
        path,
    )  # fmt: skip


def _copy_bam(source: str, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    bai = Path(f"{source}.bai")
    if bai.is_file():
        shutil.copy2(bai, Path(f"{target}.bai"))
    return str(target)


_SHARED_BAM_CACHE: list[str] = []


@pytest.fixture
def bam(tmp_path: Path, tmp_path_factory: pytest.TempPathFactory) -> str:
    """A header-only BAM; the fake steps never read its reads."""
    if not _SHARED_BAM_CACHE or not Path(_SHARED_BAM_CACHE[0]).is_file():
        _SHARED_BAM_CACHE[:] = [
            _bam(tmp_path_factory.mktemp("analyze-bam") / "sample.bam")
        ]
    return _copy_bam(_SHARED_BAM_CACHE[0], tmp_path / "in" / "sample.bam")


_ALL_STEPS = [
    "info", "mt-haplogroup", "y-haplogroup", "snp", "indel",
    "annotate:snp-indel_sample_snp", "discovery:snp-indel_sample_snp",
    "annotate:snp-indel_sample_indel", "discovery:snp-indel_sample_indel",
]  # fmt: skip


# --- workflow run: orchestration ---------------------------------------


@needs_bcftools
def test_bam_only_runs_metrics_lineage_calling_then_annotates_both_call_sets(
    fake: FakeSteps, bam: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    run = fake.run("--input", bam, "--outdir", str(out))

    assert run.code == 0
    assert run.ran == _ALL_STEPS
    assert [c[c.index("--input") + 1] for c in fake.calls[:5]] == [bam] * 5
    assert list(fake.annotated()) == [str(out / "sample_snp.vcf.gz"),
                                      str(out / "sample_indel.vcf.gz")]  # fmt: skip
    for base in ("sample_snp", "sample_indel"):
        sig = out / f"significant_snp-indel_{base}.vcf.gz"
        assert ids(sig) == ["rare", "patho"]
        assert (out / f"work_snp-indel_{base}" / "chain_annotated.vcf.gz").exists()
    report = capsys.readouterr().out
    assert "TOTAL SIGNIFICANT VARIANTS FOUND: 4" in report
    assert "[SNP-INDEL] sample_snp.vcf.gz" in report


def test_female_genome_skips_y_lineage(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    fake.gender = "Female"
    run = fake.run("--input", bam, "--outdir", str(tmp_path / "o"), "--skip-calling")
    assert run.ran == ["info", "mt-haplogroup"]


def test_changing_the_y_tree_reruns_y_lineage_on_resume(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    out = tmp_path / "o"
    fake.run("--input", bam, "--outdir", str(out), "--skip-calling")
    fake.settings["y_tree"] = "isogg"
    run = fake.run("--input", bam, "--outdir", str(out), "--skip-calling")
    assert run.ran == ["y-haplogroup"]


def test_custom_y_tree_resume_keys_on_pins_and_local_files_not_url_tokens(
    fake: FakeSteps, bam: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Issue #360 review: a signed URL's token leaked into analyze.steps.json
    # and the "settings changed" reason; editing a local tree file didn't rerun.
    markers = tmp_path / "markers.txt"
    markers.write_text("chrY\tM-X\tX\t100\tA>G\tA\tG\n", encoding="utf-8")

    def entry(token: str, version: str = "1") -> str:
        url = f"https://example.org/t.json?token={token}"
        return (
            f"\n[y_trees.mine]\nversion = '{version}'\n"
            f"tree = {{url = '{url}', sha256 = '{'a' * 64}'}}\n"
            f"positions.hg38 = '{markers.as_posix()}'\n"
        )

    fake.settings["y_tree"] = "mine"
    out = tmp_path / "o"
    documents = []
    for token in ("SECRET1", "SECRET2"):
        fake.tables = entry(token)
        run = fake.run("--input", bam, "--outdir", str(out), "--skip-calling")
        documents.append(json.dumps(run.document))
    # A rotated token with the same pin is the same tree.
    assert run.ran == []
    markers.write_text("chrY\tM-X\tX\t200\tA>G\tA\tG\n", encoding="utf-8")
    run = fake.run("--input", bam, "--outdir", str(out), "--skip-calling")
    assert run.ran == ["y-haplogroup"]

    fake.tables = entry("SECRET3", version="2")
    run = fake.run("--input", bam, "--outdir", str(out), "--skip-calling")
    assert run.ran == ["y-haplogroup"]
    documents.append(json.dumps(run.document))
    fake.tables = entry("SECRET4", version="3")
    run = fake.run("--input", bam, "--outdir", str(out), "--skip-calling", "--dry-run")
    plan = json.dumps(run.document)
    assert "settings changed: tree" in plan
    documents.append(plan)
    seen = [*documents, (out / wf.JOURNAL).read_text(encoding="utf-8"), *capsys.readouterr()]  # fmt: skip
    assert not [text for text in seen if "SECRET" in text]


def test_custom_y_tree_url_with_uppercase_scheme_stays_remote_and_redacted(
    fake: FakeSteps, bam: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Issue #360 review: "HTTPS://u:pw@..." passed as a URL but was then
    # treated as a local path, so its credentials reached the journal.
    markers = tmp_path / "markers.txt"
    markers.write_text("chrY\tM-X\tX\t100\tA>G\tA\tG\n", encoding="utf-8")
    fake.settings["y_tree"] = "mine"
    fake.tables = (
        "\n[y_trees.mine]\nversion = '1'\n"
        f"tree = {{url = 'HTTPS://user:SECRET@example.org/t.json', "
        f"sha256 = '{'a' * 64}'}}\n"
        f"positions.hg38 = '{markers.as_posix()}'\n"
    )
    out = tmp_path / "o"
    run = fake.run("--input", bam, "--outdir", str(out), "--skip-calling")
    assert "y-haplogroup" in run.ran
    seen = [json.dumps(run.document), (out / wf.JOURNAL).read_text(encoding="utf-8")]
    assert not [text for text in [*seen, *capsys.readouterr()] if "SECRET" in text]


@needs_bcftools
def test_vcf_inputs_replace_calling_and_get_annotations_for_their_type(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    vcfs = {
        name: write_vcf(tmp_path / name, [(100, "x", "50", ".")])
        for name in ("s.vcf.gz", "s_sv.vcf.gz", "s.cnv.vcf.gz")
    }
    out = tmp_path / "out"
    run = fake.run("--input", bam, "--vcf-inputs", *vcfs.values(), "--outdir", str(out))

    assert "snp" not in run.ran and "indel" not in run.ran
    # contract: each variant type gets the annotations that score it.
    assert fake.annotated() == {
        vcfs["s.vcf.gz"]: "clinvar,revel,phylop,cadd,gerp,gnomad,spliceai,"
        "alphamissense,pharmgkb,vep",
        vcfs["s_sv.vcf.gz"]: "clinvar,gnomad",
        vcfs["s.cnv.vcf.gz"]: "clinvar,gnomad",
    }
    assert sorted(p.name for p in out.glob("significant_*")) == [
        "significant_cnv_s.cnv.vcf.gz",
        "significant_cnv_s.cnv.vcf.gz.tbi",
        "significant_snp-indel_s.confidence.tsv",
        "significant_snp-indel_s.vcf.gz",
        "significant_snp-indel_s.vcf.gz.tbi",
        "significant_sv_s_sv.vcf.gz",
        "significant_sv_s_sv.vcf.gz.tbi",
    ]


@needs_bcftools
def test_only_installed_annotations_are_requested(
    fake: FakeSteps, tmp_path: Path
) -> None:
    fake.install_only("clinvar", "gnomad")
    vcf = write_vcf(tmp_path / "s.vcf.gz", [(100, "x", "50", ".")])
    fake.run("--vcf-inputs", vcf, "--outdir", str(tmp_path / "out"))
    # contract: an annotation without its data isn't asked for.
    assert fake.annotated() == {vcf: "clinvar,gnomad"}


@needs_bcftools
def test_no_annotation_data_skips_discovery_instead_of_reporting_zero(
    fake: FakeSteps, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake.install_only()
    vcf = write_vcf(tmp_path / "s.vcf.gz", [(100, "x", "50", ".")])
    out = tmp_path / "out"
    run = fake.run("--vcf-inputs", vcf, "--outdir", str(out))
    assert run.code == 0 and fake.calls == []
    # Nothing but the manifests folder and hidden files.
    assert [p.name for p in out.iterdir() if not p.name.startswith(".")] == [
        "manifests"
    ]
    assert [p.name for p in (out / "manifests").iterdir()] == ["analyze.manifest.json"]
    manifest = json.loads(
        (out / "manifests" / "analyze.manifest.json").read_text(encoding="utf-8")
    )
    skipped = [w for w in manifest["warnings"] if w["code"] == "annotation_skipped"]
    assert len(skipped) == 1
    assert skipped[0]["details"]["reason"] == "no annotation data installed"
    assert "TOTAL SIGNIFICANT VARIANTS FOUND: 0" in capsys.readouterr().out


@needs_bcftools
def test_annotation_that_writes_nothing_is_left_out_of_the_report(
    fake: FakeSteps, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    del fake.outputs["annotate chain"]
    vcf = write_vcf(tmp_path / "s.vcf.gz", [(100, "x", "50", ".")])
    run = fake.run("--vcf-inputs", vcf, "--outdir", str(tmp_path / "out"))
    assert run.ran == ["annotate:snp-indel_s"]
    assert not list((tmp_path / "out").glob("significant_*"))
    report = capsys.readouterr().out
    assert "[SNP-INDEL]" not in report
    assert "TOTAL SIGNIFICANT VARIANTS FOUND: 0" in report


@needs_bcftools
def test_confidence_thresholds_given_on_the_command_line_judge_discovery(
    fake: FakeSteps, tmp_path: Path
) -> None:
    fake.outputs["annotate chain"] = fast_bgzip_index_text(
        tmp_path / "ann.vcf.gz",
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=10000>\n"
        f"{_INFO_HEADERS['CLNSIG']}\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="a">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="d">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="q">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t100\tp\tA\tG\t50\tPASS\tCLNSIG=Pathogenic\t"
        "GT:AD:DP:GQ\t0/1:7,7:14:99\n",
    )
    vcf = write_vcf(tmp_path / "s.vcf.gz", [(100, "x", "50", ".")])
    out = tmp_path / "out"
    # 14 reads: moderate at the default depth thresholds (10, 20).
    fake.run("--vcf-inputs", vcf, "--outdir", str(out),
             "--confidence-depth", "5", "10")  # fmt: skip
    table = (out / "significant_snp-indel_s.confidence.tsv").read_text(encoding="utf-8")
    row = next(line for line in table.splitlines() if line.startswith("chr1"))
    assert "\thigh\t" in row


@pytest.mark.parametrize(
    ("failing", "step"),
    [("inspect", "info"), ("call small", "snp")],
)  # fmt: skip
def test_failing_step_stops_the_pipeline_and_names_the_command(
    fake: FakeSteps, bam: str, tmp_path: Path, failing: str, step: str
) -> None:
    fake.fail = {failing}
    run = fake.run("--input", bam, "--outdir", str(tmp_path / "o"))
    assert run.code == 1
    assert re.search(f"Subcommand failed: .* {failing} ", run.error)
    assert run.ran[-1] == step


@needs_bcftools
def test_failed_y_haplogroup_warns_and_still_calls_variants(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    # #549: on a male genome with too few chrY reads (0.5x, or a fake genome)
    # Yleaf's failure stopped the run before any variant was called.
    fake.fail = {"lineage y"}
    out = tmp_path / "o"
    run = fake.run("--input", bam, "--outdir", str(out))
    assert run.code == 0
    assert run.ran == _ALL_STEPS
    codes = [w["code"] for w in run.document.get("warnings") or []]
    assert "y_haplogroup_failed" in codes
    assert _significant(out)

    fake.fail = set()
    assert fake.run("--input", bam, "--outdir", str(out)).ran == ["y-haplogroup"]


@needs_bcftools
@pytest.mark.parametrize("reference", ["CHM13", "rCRS"])
def test_chm13_chrm_runs_the_mt_haplogroup_on_its_reference_832(
    fake: FakeSteps, tmp_path: Path, reference: str
) -> None:
    # #827 skipped the mt step on a CHM13 genome; #832 maps CHM13's chrM onto
    # the rCRS, given the reference it was aligned to. With another reference
    # the step is still skipped, and the run still calls variants.
    rcrs, chm13 = pinned_sequences()
    fasta = tmp_path / "chm13.fa"
    fasta.write_text(f">chrM\n{(chm13 if reference == 'CHM13' else rcrs)}\n", encoding="utf-8")  # fmt: skip
    chrm = f"@SQ\tSN:chrM\tLN:16569\tM5:{CHM13_CHRM_MD5}"
    bam = _bam(tmp_path / "in" / "chm13.bam", "S", chrm)
    run = fake.run("--input", bam, "--outdir", str(tmp_path / "o"), "--ref", str(fasta))
    assert run.code == 0
    skipped = reference == "rCRS"
    expected = [
        s.replace("sample_", "chm13_")
        for s in _ALL_STEPS
        if not (skipped and s == "mt-haplogroup")
    ]
    assert run.ran == expected
    codes = [w["code"] for w in run.document.get("warnings") or []]
    assert ("mt_haplogroup_skipped" in codes) is skipped


# --- workflow run: resuming ---------------------------------------------


def _significant(out: Path) -> dict[str, list[str]]:
    return {p.name: ids(p) for p in sorted(out.glob("significant_*.vcf.gz"))}


def _summary(text: str, out: Path) -> str:
    return text.split("GENOMIC ANALYSIS SUMMARY")[1].replace(str(out), "")


@needs_bcftools
def test_a_killed_run_resumes_at_the_step_it_was_in(
    fake: FakeSteps, bam: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clean = tmp_path / "clean"
    fake.run("--input", bam, "--outdir", str(clean))
    clean_report = _summary(capsys.readouterr().out, clean)

    out = tmp_path / "out"
    fake.die = "call small --variants indel"
    run = fake.run("--input", bam, "--outdir", str(out))
    assert run.code != 0
    assert run.ran == ["info", "mt-haplogroup", "y-haplogroup", "snp", "indel"]
    capsys.readouterr()

    fake.die = None
    run = fake.run("--input", bam, "--outdir", str(out))
    # The finished steps are skipped; the half-written indels are redone.
    assert run.ran == _ALL_STEPS[4:]
    assert _significant(out) == _significant(clean)
    assert _summary(capsys.readouterr().out, out) == clean_report

    run = fake.run("--input", bam, "--outdir", str(out))
    assert run.ran == [] and fake.calls == []
    assert _significant(out) == _significant(clean)


@needs_bcftools
def test_a_rerun_waits_for_a_killed_runs_tools_and_never_keeps_their_output(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    clean = tmp_path / "clean"
    fake.run("--input", bam, "--outdir", str(clean))
    out = tmp_path / "out"
    indels = out / "sample_indel.vcf.gz"
    fake.die, fake.writer = "call small --variants indel", True
    fake.skip_existing = {"call small --variants indel"}
    writer = None
    try:
        assert fake.run("--input", bam, "--outdir", str(out)).code != 0
        pid = int((fake.home / "writer.pid").read_text(encoding="utf-8"))
        with suppress(psutil.NoSuchProcess, psutil.ZombieProcess):
            writer = psutil.Process(pid)
        fake.die = None
        run = fake.run("--input", bam, "--outdir", str(out))
        if run.code:
            assert re.search(f"still writing.*pid {pid}", run.error) and not fake.calls
    finally:
        if writer:
            with suppress(psutil.NoSuchProcess, psutil.ZombieProcess):
                writer.kill()
                writer.wait(timeout=5)
    if run.code:
        run = fake.run("--input", bam, "--outdir", str(out))
    assert run.ran == _ALL_STEPS[4:]
    assert ids(indels) == ids(clean / "sample_indel.vcf.gz")
    assert _significant(out) == _significant(clean)
    assert not list(out.glob(".wgse-step-*"))


@needs_bcftools
def test_changed_inputs_settings_or_outputs_redo_only_the_steps_they_affect(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    fake.run("--input", bam, "--outdir", str(out))

    # A truncated call set is redone, with what was made from it.
    snps = out / "sample_snp.vcf.gz"
    snps.write_bytes(snps.read_bytes()[:20])
    run = fake.run("--input", bam, "--outdir", str(out))
    assert run.ran == [
        "snp",
        "annotate:snp-indel_sample_snp",
        "discovery:snp-indel_sample_snp",
    ]
    assert list(fake.annotated()) == [str(snps)]

    # New thresholds only refilter.
    run = fake.run("--input", bam, "--outdir", str(out),
                   "--confidence-depth", "5", "10")  # fmt: skip
    assert run.ran == [
        "discovery:snp-indel_sample_snp",
        "discovery:snp-indel_sample_indel",
    ]
    assert fake.calls == []

    _bam(Path(bam), sample="another sample")
    run = fake.run("--input", bam, "--outdir", str(out),
                   "--confidence-depth", "5", "10")  # fmt: skip
    assert run.ran == _ALL_STEPS


@needs_bcftools
def test_863_missing_reference_evidence_reruns_the_snp_step(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    """Issue #863: with config reference_evidence = gvcf, the SNP step writes
    the sample's one gVCF, and a lost gVCF index is made again."""
    fake.settings["reference_evidence"] = "gvcf"
    out = tmp_path / "out"
    fake.run("--input", bam, "--outdir", str(out))
    evidence = {c[c.index("--variants") + 1]: c[c.index("--reference-evidence") + 1] for c in fake.calls
                if c[:2] == ["call", "small"]}  # fmt: skip
    assert evidence == {"snp": "gvcf", "indel": "none"}

    Path(out, "sample_snp.indel.g.vcf.gz.tbi").unlink()
    run = fake.run("--input", bam, "--outdir", str(out))
    assert run.ran[0] == "snp" and "indel" not in run.ran
    assert Path(out, "sample_snp.indel.g.vcf.gz.tbi").is_file()


@needs_bcftools
def test_982_default_baq_resumes_pre_baq_caller_journal_without_rerunning(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    from wgsextract_cli.core.steps import ResumePolicy, Step, StepJournal

    out = tmp_path / "out"
    initial = fake.run("--input", bam, "--outdir", str(out))
    assert initial.code == 0
    with StepJournal(
        out / "analyze.steps.json", "workflow run", ResumePolicy()
    ) as journal:
        for name in ("snp", "indel"):
            old_command = [
                "vcf", name, "--input", bam, "--outdir", str(out),
            ]  # fmt: skip
            journal.migrate_params(
                name,
                lambda params, command=old_command: {**params, "command": command},
            )
        # Persist the legacy parameters without changing callers' producer IDs.
        with journal.running(journal.decide(Step("legacy-journal-fixture"))):
            pass

    resumed = fake.run("--input", bam, "--outdir", str(out))
    assert resumed.code == 0 and not resumed.ran
    assert fake.calls == []


@needs_bcftools
def test_982_changing_baq_reruns_both_callers_on_resume(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    for mode in ("false", "true", "false"):
        fake.tables = f"\nbaq = {mode}\n"
        run = fake.run("--input", bam, "--outdir", str(out))
        assert run.code == 0
        assert {"snp", "indel"} <= set(run.ran)
        if mode == "true":
            assert not {"info", "mt-haplogroup", "y-haplogroup"} & set(run.ran)
        resumed = fake.run("--input", bam, "--outdir", str(out))
        assert resumed.code == 0 and not resumed.ran


@needs_bcftools
def test_updated_reference_or_annotation_data_redo_the_steps_that_read_them(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    fasta = fake.reference = tmp_path / "ref.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    fake.run("--input", bam, "--outdir", str(out))

    Path(str(fake.settings["clinvar_vcf_path"])).write_text("clinvar release 2", encoding="utf-8")  # fmt: skip
    run = fake.run("--input", bam, "--outdir", str(out))
    assert [s for s in run.ran if not s.startswith("discovery")] == [
        "annotate:snp-indel_sample_snp", "annotate:snp-indel_sample_indel"
    ]  # fmt: skip

    fasta.write_text(">chr1\nACGA\n", encoding="utf-8")
    run = fake.run("--input", bam, "--outdir", str(out))
    assert [s for s in run.ran if not s.startswith("discovery")] == [
        "snp", "annotate:snp-indel_sample_snp"
    ]  # fmt: skip


@needs_bcftools
def test_858_edited_file_in_vep_cache_reruns_annotation(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    # Issue #858: a changed file inside VEP's cache directory kept old results.
    release = Path(str(fake.settings["vep_cache_directory"]), "homo_sapiens", "116")
    release.mkdir(parents=True)
    (release / "info.txt").write_text("release-one", encoding="utf-8")
    out = tmp_path / "out"
    fake.run("--input", bam, "--outdir", str(out))
    assert fake.run("--input", bam, "--outdir", str(out)).ran == []

    (release / "info.txt").write_text("release-two", encoding="utf-8")
    # A later edit: a second on, for filesystems with coarse timestamps.
    mtime = (release / "info.txt").stat().st_mtime_ns + 1_000_000_000
    os.utime(release / "info.txt", ns=(mtime, mtime))
    run = fake.run("--input", bam, "--outdir", str(out))
    assert run.ran == _ALL_STEPS[5:]
    assert list(fake.annotated()) == [
        str(out / "sample_snp.vcf.gz"), str(out / "sample_indel.vcf.gz")
    ]  # fmt: skip


@needs_bcftools
def test_dry_run_plans_and_forced_steps_rerun_with_what_uses_them(
    fake: FakeSteps, bam: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    fake.run("--input", bam, "--outdir", str(out), "--dry-run")
    assert fake.calls == [] and not (out / wf.JOURNAL).exists()
    plan = capsys.readouterr().out
    assert "info" in plan and "annotate:snp-indel_sample_snp" in plan
    assert "not run before" in plan

    fake.run("--input", bam, "--outdir", str(out))
    capsys.readouterr()
    fake.run("--input", bam, "--outdir", str(out), "--force-step", "snp",
             "--dry-run")  # fmt: skip
    plan = capsys.readouterr().out
    assert fake.calls == []
    assert re.search(
        r"discovery:snp-indel_sample_snp +run +step annotate:snp-indel_sample_snp", plan
    )
    assert re.search(r"discovery:snp-indel_sample_indel +skip +complete", plan)

    run = fake.run("--input", bam, "--outdir", str(out), "--force-step", "annotate")
    assert run.ran == _ALL_STEPS[5:]
    run = fake.run("--input", bam, "--outdir", str(out), "--force")
    assert run.ran == _ALL_STEPS


def test_missing_inputs_are_reported_before_anything_runs(
    fake: FakeSteps, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    missing = str(tmp_path / "nope.bam")
    with pytest.raises(WGSExtractError, match="nope.bam") as err:
        run_wgsextract("workflow", "run", "--input", missing,
                       "--vcf-inputs", str(tmp_path), "--outdir", str(out))  # fmt: skip
    assert "directory" in str(err.value)
    assert fake.calls == [] and not out.exists()


def test_no_input_and_no_vcf_is_an_error(fake: FakeSteps, tmp_path: Path) -> None:
    run = fake.run("--outdir", str(tmp_path / "out"))
    assert run.code != 0
    assert fake.calls == []


@needs_bcftools
def test_configured_vcf_input_paths_are_used_without_vcf_inputs(
    fake: FakeSteps, tmp_path: Path
) -> None:
    a = write_vcf(tmp_path / "a.vcf.gz", [(100, "x", "50", ".")])
    b = write_vcf(tmp_path / "b_sv.vcf.gz", [(100, "x", "50", ".")])
    fake.settings["vcf_input_paths"] = f"{a} {b}"
    out = tmp_path / "out"
    fake.run("--outdir", str(out))
    assert sorted(p.name for p in out.glob("significant_*.vcf.gz")) == [
        "significant_snp-indel_a.vcf.gz",
        "significant_sv_b_sv.vcf.gz",
    ]


@needs_bcftools
def test_vcfs_sharing_a_stem_get_separate_outputs(
    fake: FakeSteps, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    vcfs = [
        write_vcf(tmp_path / n, [(100, "x", "50", ".")])
        for n in ("NA12878.snp.vcf.gz", "NA12878.indel.vcf.gz")
    ]
    fake.run("--vcf-inputs", *vcfs, "--outdir", str(tmp_path / "out"))
    shown = re.findall(r"Results file: (\S+)", capsys.readouterr().out)
    assert len(shown) == 2 and len(set(shown)) == 2
    assert all(Path(path).is_file() for path in shown)


# --- discovery filter -----------------------------------------------------------


@needs_bcftools
@pytest.mark.parametrize(
    ("v_type", "kept"),
    [
        ("snp-indel", ["rare", "nofreq", "patho", "revel"]),
        # REVEL scores missense SNVs; it plays no part for SVs and CNVs.
        ("sv", ["rare", "nofreq", "patho"]),
    ],
)
def test_discovery_keeps_rare_pathogenic_or_damaging_variants(
    tmp_path: Path, v_type: str, kept: list[str]
) -> None:
    ann = write_vcf(
        tmp_path / "ann.vcf.gz",
        [
            (100, "rare", "50", "GNOMAD_AF=0.001"),
            (200, "nofreq", "50", "."),
            (300, "common", "50", "GNOMAD_AF=0.3;CLNSIG=Benign;REVEL=0.2"),
            (400, "patho", "50", "GNOMAD_AF=0.3;CLNSIG=Pathogenic"),
            (500, "revel", "50", "GNOMAD_AF=0.3;REVEL=0.9"),
        ],
        ["GNOMAD_AF", "CLNSIG", "REVEL"],
    )
    out = str(tmp_path / "sig.vcf.gz")
    assert wf.run_discovery_filter(ann, v_type, out) == len(kept)
    assert ids(out) == kept
    assert Path(out + ".tbi").exists()


@needs_bcftools
def test_discovery_recognizes_info_id_after_other_attributes(tmp_path: Path) -> None:
    ann = write_vcf(
        tmp_path / "ann.vcf.gz",
        [
            (100, "rare", "50", "GNOMAD_AF=0.001"),
            (200, "common", "50", "GNOMAD_AF=0.5"),
        ],
        header='##INFO=<Number=A,Type=Float,ID=GNOMAD_AF,Description="Frequency">',
    )
    out = str(tmp_path / "sig.vcf.gz")
    wf.run_discovery_filter(ann, "snp-indel", out)
    assert ids(out) == ["rare"]


@needs_bcftools
def test_discovery_without_annotations_falls_back_to_quality(tmp_path: Path) -> None:
    ann = write_vcf(
        tmp_path / "ann.vcf.gz", [(100, "low", "10", "."), (200, "high", "60", ".")]
    )
    out = str(tmp_path / "sig.vcf.gz")
    assert wf.run_discovery_filter(ann, "cnv", out) == 1
    assert ids(out) == ["high"]


@needs_bcftools
def test_discovery_reports_zero_for_no_matches(tmp_path: Path) -> None:
    ann = write_vcf(
        tmp_path / "ann.vcf.gz", [(100, "c", "50", "GNOMAD_AF=0.5")], ["GNOMAD_AF"]
    )
    assert wf.run_discovery_filter(ann, "snp-indel", str(tmp_path / "s.vcf.gz")) == 0


def test_discovery_failure_is_a_wgsextract_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.vcf.gz"
    bad.write_text("not a vcf", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="Discovery filter failed for sv"):
        wf.run_discovery_filter(str(bad), "sv", str(tmp_path / "out.vcf.gz"))


@needs_bcftools
def test_discovery_ignores_a_format_af_tag(tmp_path: Path) -> None:
    ann = write_vcf(
        tmp_path / "ann.vcf.gz",
        [
            (100, "patho", "50", "CLNSIG=Pathogenic"),
            (200, "benign", "50", "CLNSIG=Benign"),
        ],
        ["CLNSIG"],
        header='##FORMAT=<ID=AF,Number=A,Type=Float,Description="VAF">',
    )
    out = str(tmp_path / "sig.vcf.gz")
    assert wf.run_discovery_filter(ann, "snp-indel", out) == 1


# --- child subcommands -------------------------------------------------------------


@pytest.mark.parametrize(
    "keep_awake,configured,flag",
    [
        (None, True, "--keep-awake"),  # the configured setting, made explicit
        (True, True, "--keep-awake"),
        (False, True, "--no-keep-awake"),
        (False, False, None),
    ],
)
def test_subcommand_forwards_ref_threads_debug_and_config(
    fake: FakeSteps,
    bam: str,
    tmp_path: Path,
    keep_awake: bool | None,
    configured: bool,
    flag: str | None,
) -> None:
    own = tmp_path / "own.toml"
    own.write_text(f"keep_awake = {str(configured).lower()}\n", encoding="utf-8")
    sleep = {None: [], True: ["--keep-awake"], False: ["--no-keep-awake"]}[keep_awake]
    fake.prepare()
    main(["--config", str(own), *sleep, "workflow", "run", "--input", bam,
          "--outdir", str(tmp_path / "out"), "--ref", str(tmp_path), "--threads", "2",
          "--debug", "--force", "--skip-calling"])  # fmt: skip
    info = fake.calls[0]
    # contract: each step runs with the run's config, sleep override,
    # reference, threads and debug. --force reruns the steps; the steps
    # themselves have no --force, so it is not passed on.
    assert info[: info.index("inspect")] == [
        "--config",
        str(own),
        *([flag] if flag else []),
    ]
    assert info[info.index("--ref") :][:6] == [
        "--ref", str(tmp_path), "--threads", "2", "--debug", "--result-file"
    ]  # fmt: skip


def test_subcommand_without_ref_uses_the_configured_library(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    fake.settings["reference_library"] = str(tmp_path)
    fake.run("--input", bam, "--outdir", str(tmp_path / "a"), "--skip-calling")
    assert fake.calls[0][fake.calls[0].index("--ref") + 1] == str(tmp_path)
    del fake.settings["reference_library"]
    fake.run("--input", bam, "--outdir", str(tmp_path / "b"), "--skip-calling")
    assert "--ref" not in fake.calls[0]


def test_console_text_survives_a_narrow_stdout_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Ascii:
        encoding = "ascii"

    monkeypatch.setattr(sys, "stdout", Ascii())
    assert wf._safe_console_text("Sample Zoë") == "Sample Zo?"
    assert wf._safe_console_text("plain") == "plain"


# --- end to end: real chain-annotate subprocess ----------------------------------


@needs_bcftools
def test_vcf_input_end_to_end_with_clinvar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Annotate with a tiny ClinVar through the real `annotate chain`."""
    clinvar = write_vcf(
        tmp_path / "clinvar.vcf.gz",
        [(100, "cv1", ".", "CLNSIG=Pathogenic"), (200, "cv2", ".", "CLNSIG=Benign")],
        ["CLNSIG"],
        header='##INFO=<ID=CLNDN,Number=.,Type=String,Description="d">',
    )
    lib = tmp_path / "lib"
    lib.mkdir()
    cfg = tmp_path / "config.toml"
    # Literal strings: TOML would read a Windows path's backslashes as escapes.
    cfg.write_text(
        f"reference_library = '{lib}'\nclinvar_vcf_path = '{clinvar}'\n"
        + state_directory_setting(tmp_path), encoding="utf-8"
    )  # fmt: skip

    calls = write_vcf(
        tmp_path / "me.vcf.gz",
        [(100, "a", "50", "."), (200, "b", "50", "."), (300, "c", "50", ".")],
    )
    from tests.reference_fixture_helpers import reference_for_vcf

    reference_for_vcf(lib / "genomes" / "hg38.fa.gz", calls)
    out = tmp_path / "out"
    main(["--config", str(cfg), "workflow", "run", "--vcf-inputs", calls,
          "--outdir", str(out), "--threads", "1"])  # fmt: skip

    sig = out / "significant_snp-indel_me.vcf.gz"
    assert ids(sig) == ["a"]
    assert "TOTAL SIGNIFICANT VARIANTS FOUND: 1" in capsys.readouterr().out


# --- batch ----------------------------------------------------------------------


def write_batch(path: Path, rows: list[list[str]], delimiter: str = ",") -> str:
    with open(path, "w", encoding="utf-8", newline="") as f:
        csv.writer(f, delimiter=delimiter).writerows(rows)
    return str(path)


def analysed(out: Path) -> set[str]:
    """The sample folders of ``out`` holding an alignment's metrics."""
    return {p.parent.name for p in out.glob("*/*.wgse_info.json")}


def test_batch_runs_each_sample_in_its_own_directory(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    other = _copy_bam(bam, tmp_path / "other.bam")
    batch = write_batch(
        tmp_path / "b.csv",
        [["name", "input", "vcf"], ["A", bam, ""], ["B", other, ""]],
    )
    out = tmp_path / "out"
    fake.run("--batch", batch, "--outdir", str(out), "--skip-calling")
    assert (out / "A" / "sample.bam.wgse_info.json").exists()
    assert (out / "B" / "other.bam.wgse_info.json").exists()


@needs_bcftools
def test_batch_tsv_with_alternate_headers_and_comma_separated_vcfs(
    fake: FakeSteps, tmp_path: Path
) -> None:
    a = write_vcf(tmp_path / "a.vcf.gz", [(100, "x", "50", ".")])
    b = write_vcf(tmp_path / "a_sv.vcf.gz", [(100, "x", "50", ".")])
    batch = write_batch(
        tmp_path / "b.tsv", [["Sample", "BAM", "VCFs"], ["S1", "", f"{a}, {b}"]], "\t"
    )
    out = tmp_path / "out"
    fake.run("--batch", batch, "--outdir", str(out))
    assert sorted(p.name for p in (out / "S1").glob("significant_*.vcf.gz")) == [
        "significant_snp-indel_a.vcf.gz",
        "significant_sv_a_sv.vcf.gz",
    ]


def test_batch_failing_sample_does_not_stop_the_others(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    batch = write_batch(
        tmp_path / "b.csv",
        [
            ["name", "input", "vcf"],
            ["gone", str(tmp_path / "missing.bam"), ""],
            ["empty", "", ""],
            ["ok", bam, ""],
        ],
    )
    out = tmp_path / "out"
    run = fake.run("--batch", batch, "--outdir", str(out), "--skip-calling")
    assert run.code == 1
    assert run.error.endswith("sample(s): gone, empty")
    assert analysed(out) == {"ok"}


def test_batch_file_must_exist(fake: FakeSteps, tmp_path: Path) -> None:
    run = fake.run("--batch", str(tmp_path / "none.csv"))
    assert run.code != 0 and "Batch file not found" in run.error


@needs_bcftools
def test_batch_gen_output_drives_a_batch_run(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    scan = tmp_path / "scan"
    alice = _copy_bam(bam, scan / "a" / "alice.bam")
    write_vcf(scan / "a" / "alice.snp.vcf.gz", [(100, "x", "50", ".")])
    write_vcf(scan / "a" / "alice_SV.vcf.gz", [(100, "x", "50", ".")])
    (scan / "b").mkdir()
    write_vcf(scan / "b" / "bob.vcf.gz", [(100, "x", "50", ".")])
    Path(scan / "b" / "notes.txt").write_text("x", encoding="utf-8")
    batch = tmp_path / "batch.csv"

    run_wgsextract(
        "workflow", "batch", "--directory", str(scan), "--output", str(batch)
    )
    rows = list(csv.DictReader(batch.open(encoding="utf-8")))
    assert [r["name"] for r in rows] == ["alice", "bob"]
    assert rows[0]["input"] == alice
    assert sorted(rows[0]["vcf"].split(";")) == [
        str(scan / "a" / "alice.snp.vcf.gz"),
        str(scan / "a" / "alice_SV.vcf.gz"),
    ]
    assert rows[1] == {
        "name": "bob",
        "input": "",
        "vcf": str(scan / "b" / "bob.vcf.gz"),
    }

    out = tmp_path / "out"
    fake.run("--batch", str(batch), "--outdir", str(out))
    assert analysed(out) == {"alice"}
    assert sorted(p.relative_to(out).as_posix()
                  for p in out.glob("*/significant_*.vcf.gz")) == [
        "alice/significant_snp-indel_alice.snp.vcf.gz",
        "alice/significant_sv_alice_SV.vcf.gz",
        "bob/significant_snp-indel_bob.vcf.gz",
    ]  # fmt: skip


def test_batch_gen_requires_an_existing_directory(tmp_path: Path) -> None:
    with pytest.raises(WGSExtractError, match="Directory not found"):
        run_wgsextract("workflow", "batch", "--directory", str(tmp_path / "x"))


def test_configured_batch_file_runs_each_sample_once(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    fake.settings["batch_file_path"] = write_batch(
        tmp_path / "b.csv", [["name", "input", "vcf"], ["A", bam, ""]]
    )
    out = tmp_path / "out"
    fake.run("--outdir", str(out), "--skip-calling")
    assert analysed(out) == {"A"}
    assert [c[0] for c in fake.calls].count("inspect") == 1


@needs_bcftools
def test_batch_sample_without_vcfs_ignores_configured_vcf_input_paths(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    fake.settings["vcf_input_paths"] = write_vcf(
        tmp_path / "x.vcf.gz", [(1, "x", "50", ".")]
    )
    batch = write_batch(tmp_path / "b.csv", [["name", "input", "vcf"], ["A", bam, ""]])
    out = tmp_path / "out"
    fake.run("--batch", batch, "--outdir", str(out), "--skip-calling")
    assert analysed(out) == {"A"}
    assert not list(out.glob("**/significant_*"))


@pytest.mark.parametrize("second_name", ["", "sample2", "Sample2"])
def test_batch_rejects_colliding_folders_before_running_any_sample(
    fake: FakeSteps, bam: str, tmp_path: Path, second_name: str
) -> None:
    other = _copy_bam(bam, tmp_path / "other" / Path(bam).name)
    batch = write_batch(
        tmp_path / "batch.csv",
        [["name", "input"], ["sample2", bam], [second_name, other]],
    )
    out = tmp_path / "out"
    run = fake.run("--batch", batch, "--outdir", str(out), "--skip-calling")
    assert run.code != 0 and "sample2" in run.error
    assert not fake.calls
    assert not (out / "sample2").exists()


def test_batch_sample_names_stay_inside_outdir_and_blank_names_differ(
    fake: FakeSteps, bam: str, tmp_path: Path
) -> None:
    batch = tmp_path / "batch.csv"
    batch.write_text(f"name,input\n../escape,{bam}\n,{bam}\n,{bam}\n", encoding="utf-8")
    out = tmp_path / "out"
    run = fake.run("--batch", str(batch), "--outdir", str(out))
    assert run.code == 1 and "../escape" in run.error
    assert not (tmp_path / "escape").exists()
    dirs = [p.name for p in out.iterdir() if p.is_dir() and p.name != "manifests"]
    assert sorted(dirs) == ["sample2", "sample3"]


def test_batch_gen_refuses_two_alignments_with_one_sample_name(tmp_path: Path) -> None:
    for d in ("d1", "d2"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "child.bam").write_text("x", encoding="utf-8")
    (tmp_path / "d1" / "significant_snp-indel_child.vcf.gz").write_text("x", encoding="utf-8")  # fmt: skip
    with pytest.raises(WGSExtractError, match="would both be sample child"):
        run_wgsextract(
            "workflow",
            "batch",
            "--directory",
            str(tmp_path),
            "--output",
            str(tmp_path / "b.csv"),
        )


def test_2606_p7_analyze_results_honors_workflows_monkeypatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the #2606 lookup contract after the #2836 workflow module moves."""
    from types import SimpleNamespace

    from wgsextract_cli.commands.workflow import _results as _analyze_results

    seen: list[list[str]] = []
    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **_kwargs: object) -> object:
        seen.append(cmd)
        if cmd[:3] == ["bcftools", "view", "-h"]:
            return SimpleNamespace(
                stdout=(
                    '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="c">\n'
                    '##INFO=<ID=SpliceAI,Number=.,Type=String,Description="s">\n'
                    '##INFO=<ID=CUSTOM_COL,Number=.,Type=String,Description="x">\n'
                )
            )
        return SimpleNamespace(stdout="")

    def fake_label_vcf(
        _ann: str,
        _out: str,
        _thresholds: object,
        *,
        include: str,
        summary_columns: tuple[str, ...],
        **_kwargs: object,
    ) -> object:
        captured["include"] = include
        captured["summary_columns"] = summary_columns
        return SimpleNamespace(records=0, carried=0, counts={"high": 0})

    fake_vc = SimpleNamespace(
        LABELS=("high",),
        thresholds_from=lambda: SimpleNamespace(),
        label_vcf=fake_label_vcf,
        write_table=lambda *_args, **_kwargs: None,
        record=lambda *_args, **_kwargs: None,
        clinical_count=lambda _s: 0,
    )

    monkeypatch.setattr(wf, "run_command", fake_run)
    monkeypatch.setattr(wf, "variant_confidence", fake_vc)
    monkeypatch.setattr(wf, "SPLICEAI_HIGH_EXPR", 'INFO/SpliceAI ~ "CUSTOM_SPLICE"')
    monkeypatch.setattr(wf, "CLINVAR_PATHOGENIC_EXPR", 'INFO/CLNSIG ~ "CUSTOM_CLIN"')
    monkeypatch.setattr(wf, "DISCOVERY_COLUMNS", ("CLNSIG", "CUSTOM_COL"))

    out_vcf = str(tmp_path / "out.vcf.gz")
    count = _analyze_results.run_discovery_filter(
        str(tmp_path / "in.vcf.gz"), "snp-indel", out_vcf
    )
    assert count == 0
    assert seen and seen[0][0] == "bcftools" and "view" in seen[0] and "-h" in seen[0]
    assert captured["include"] == (
        'INFO/CLNSIG ~ "CUSTOM_CLIN" || INFO/SpliceAI ~ "CUSTOM_SPLICE"'
    )
    assert captured["summary_columns"] == ("CLNSIG", "CUSTOM_COL")


def test_2606_p7_run_vcf_workflow_honors_chain_monkeypatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep annotation lookup on its canonical module after #2836."""
    from types import SimpleNamespace

    from wgsextract_cli.commands.annotate import chain
    from wgsextract_cli.core.steps import ResumePolicy, StepJournal

    vcf = tmp_path / "sample.vcf.gz"
    vcf.write_text("", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    job = wf.AnalyzeJob(
        input=str(vcf),
        outdir=str(out),
        ref=None,
        threads=1,
        keep_awake=False,
    )

    # 1. Patching chain.skip_reason skips all annotations cleanly.
    skip_calls: list[str] = []

    def all_skipped(ann: str, _lib: object) -> str:
        skip_calls.append(ann)
        return "patched skip"

    monkeypatch.setattr(chain, "skip_reason", all_skipped)
    with StepJournal(out / "skip.steps.json", "analyze", ResumePolicy()) as journal:
        result = wf.run_vcf_workflow(job, str(vcf), "snp-indel", str(out), journal)
    assert result is None
    assert "clinvar" in skip_calls

    # 2. Patching chain.skip_reason, chain.dataset, and chain.vep_step_engine
    #    reaches the annotate Step inputs and tools built by run_vcf_workflow.
    fake_vep_cache = str(tmp_path / "patched-vep-cache")
    dataset_calls: list[str] = []
    engine_calls: list[object] = []
    recorded_steps: list[object] = []

    monkeypatch.setattr(
        chain, "skip_reason", lambda ann, _lib: None if ann == "vep" else "skip"
    )
    monkeypatch.setattr(
        chain,
        "dataset",
        lambda ann, _lib: (dataset_calls.append(ann), fake_vep_cache)[1],
    )
    monkeypatch.setattr(
        chain,
        "vep_step_engine",
        lambda lib: (engine_calls.append(lib), SimpleNamespace(tool="patched-vep"))[1],
    )
    monkeypatch.setattr(
        wf,
        "run_step",
        lambda _j, step, _action, **_kw: (
            recorded_steps.append(step),
            (SimpleNamespace(), {}),
        )[1],
    )
    with StepJournal(
        out / "plan.steps.json", "analyze", ResumePolicy(dry_run=True)
    ) as journal:
        wf.run_vcf_workflow(job, str(vcf), "snp-indel", str(out), journal)
    assert dataset_calls == ["vep"]
    assert len(engine_calls) == 1
    assert recorded_steps and recorded_steps[0].inputs["dataset:vep"] == fake_vep_cache
    assert "patched-vep" in recorded_steps[0].tools
