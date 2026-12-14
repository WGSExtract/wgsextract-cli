"""Focused personal_report evidence regressions."""

import gzip
import json
import os
import shutil
import time
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

import pytest

from tests import test_personal_report as _pr_mod
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.test_personal_report import (
    TSV_HEADER as TSV_HEADER,
)
from tests.test_personal_report import (
    _cli as _cli,
)
from tests.test_personal_report import (
    _manifest as _manifest,
)
from tests.test_personal_report import (
    _touch as _touch,
)
from tests.test_personal_report import (
    _two_people as _two_people,
)
from tests.test_personal_report import (
    _validate_report as _validate_report,
)
from tests.test_personal_report import (
    sample as sample,
)
from tests.test_personal_report import (
    served_lists as served_lists,
)
from tests.vcf_pipeline_helpers import _command_names_snapshot
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import personal_report as pr
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import UsageError

_PARSER_IGNORED_SETTINGS = frozenset(
    {"state_directory", "reference_library", "genome_library"}
)


@cache
def _real_build_parser() -> Any:
    from wgsextract_cli.cli import parser as cli_parser

    return cli_parser.build_parser


def _parser_settings_snapshot() -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key not in _PARSER_IGNORED_SETTINGS
        )
    )


@lru_cache(maxsize=16)
def _cached_parser_for(
    settings_snapshot: tuple[tuple[str, str], ...],
    command_names: tuple[tuple[str, str], ...],
    lazy: bool,
) -> tuple[Any, Any]:
    del settings_snapshot, command_names
    return _real_build_parser()(lazy=lazy)


@pytest.fixture(autouse=True)
def _fast_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    _real_build_parser()
    monkeypatch.setattr(
        _pr_mod,
        "cached_lazy_parser",
        lambda: _cached_parser_for(
            _parser_settings_snapshot(), _command_names_snapshot(), True
        ),
    )
    monkeypatch.setattr(
        _pr_mod,
        "cached_eager_parser",
        lambda: _cached_parser_for(
            _parser_settings_snapshot(), _command_names_snapshot(), False
        ),
    )


@pytest.fixture(scope="module")
def _evidence_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "personal-report-evidence")


_PROVENANCE_STAGE1_FILES = (
    "first/sample.bam",
    "first/sample.bam.bai",
    "first/sample_sorted.bam",
    "first/sample_sorted.bam.bai",
    "first/sample_sorted.bam_chromosomes.tsv",
    "first/sample_sorted.bam_qc.tsv",
    "first/manifests/sample_sorted.bam.manifest.json",
    "first/manifests/sample_sorted.bam.wgse_info.json",
    "first/manifests/sample_sorted.bam_chromosomes.tsv.manifest.json",
    "second/sample.bam",
    "second/sample.bam.bai",
)
_PROVENANCE_STAGE2_FILES = (
    "second/sample.bam_chromosomes.tsv",
    "second/sample.bam_qc.tsv",
    "second/manifests/sample.bam.wgse_info.json",
    "second/manifests/sample.bam_chromosomes.tsv.manifest.json",
)


def _rewrite_json_paths(
    value: Any, old: str, new: str, old_posix: str, new_posix: str
) -> Any:
    if isinstance(value, str):
        updated = value.replace(old, new)
        if old_posix != old:
            updated = updated.replace(old_posix, new_posix)
        return updated
    if isinstance(value, list):
        return [
            _rewrite_json_paths(item, old, new, old_posix, new_posix) for item in value
        ]
    if isinstance(value, dict):
        return {
            key: _rewrite_json_paths(item, old, new, old_posix, new_posix)
            for key, item in value.items()
        }
    return value


def _copy_provenance_stage(
    cached: Path,
    template_shared: str,
    dest_folder: Path,
    rel_paths: tuple[str, ...],
) -> None:
    old_posix = Path(template_shared).as_posix()
    new_str = str(dest_folder)
    new_posix = dest_folder.as_posix()
    for rel in rel_paths:
        src = cached / "shared" / rel
        dst = dest_folder / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if rel.endswith(".manifest.json"):
            doc = json.loads(src.read_text(encoding="utf-8"))
            rewritten = _rewrite_json_paths(
                doc, template_shared, new_str, old_posix, new_posix
            )
            dst.write_text(json.dumps(rewritten), encoding="utf-8")
        else:
            shutil.copy2(src, dst)


def _cached_provenance_workspace(
    cache_dir: Path,
) -> tuple[Path, str, tuple[str, str]]:
    samtools = get_tool_path("samtools")
    assert samtools is not None
    entries = (("first", "A"), ("second", "T"))

    def _build(root: Path) -> None:
        shared = (root / "shared").resolve()
        first, second = shared / "first", shared / "second"
        for label, base in entries:
            directory = shared / label
            directory.mkdir(parents=True, exist_ok=True)
            sam_to_bam(
                [
                    "@HD\tVN:1.6\tSO:coordinate",
                    "@SQ\tSN:chr1\tLN:1000",
                    f"read\t0\tchr1\t1\t60\t1M\t*\t0\t0\t{base}\tI",
                ],
                directory / "sample.bam",
            )
        steps = (
            (
                (
                    "reads",
                    "sort",
                    "--input",
                    str(first / "sample.bam"),
                    "--outdir",
                    str(first),
                    "--threads",
                    "1",
                    "--json",
                ),
                first / "manifests" / "sample_sorted.bam.manifest.json",
            ),
            (
                (
                    "info",
                    "--input",
                    str(first / "sample_sorted.bam"),
                    "--outdir",
                    str(first),
                    "--format",
                    "tsv",
                    "--json",
                ),
                first / "manifests" / "sample_sorted.bam_chromosomes.tsv.manifest.json",
            ),
            (
                (
                    "info",
                    "--input",
                    str(second / "sample.bam"),
                    "--outdir",
                    str(second),
                    "--format",
                    "tsv",
                    "--json",
                ),
                second / "manifests" / "sample.bam_chromosomes.tsv.manifest.json",
            ),
        )
        reported_manifests: list[str] = []
        for argv, expected_manifest in steps:
            code, out = _cli(*argv)
            assert code == 0, out
            payload = json.loads(out)
            manifest = Path(payload["manifest"]).resolve()
            assert manifest == expected_manifest.resolve(), (
                f"unexpected manifest path for {argv[:2]}: {manifest} != {expected_manifest}"
            )
            assert manifest.is_file()
            reported_manifests.append(manifest.relative_to(shared).as_posix())
        (root / "template_meta.json").write_text(
            json.dumps(
                {
                    "shared": str(shared),
                    "first_manifests": reported_manifests[:2],
                }
            ),
            encoding="utf-8",
        )

    names = (
        "template_meta.json",
        *(f"shared/{rel}" for rel in _PROVENANCE_STAGE1_FILES),
        *(f"shared/{rel}" for rel in _PROVENANCE_STAGE2_FILES),
    )
    cached = atomic_fixture_cache(
        cache_dir,
        json.dumps(("provenance-workspace-v2", entries)).encode("utf-8"),
        source_files=(Path(__file__),),
        tools=(samtools,),
        names=names,
        build=_build,
    )
    meta = json.loads((cached / "template_meta.json").read_text(encoding="utf-8"))
    sorted_rel, descendant_rel = meta["first_manifests"]
    return cached, meta["shared"], (sorted_rel, descendant_rel)


def test_an_input_limits_the_report_to_that_samples_runs(tmp_path):
    folder = _two_people(tmp_path / "shared")
    alice = folder / "Alice.cram"
    vcf = _touch(folder / "Alice.snps.vcf.gz")
    _manifest(
        folder,
        "Alice_snps",
        "call small",
        inputs=((alice, "input"),),
        outputs=((vcf, "vcf"),),
    )
    _manifest(  # on a file made from Alice's alignment
        folder,
        "Alice_pharmcat",
        "health pgx",
        inputs=((vcf, "vcf_input"),),
        status="failed",
    )
    report = pr.build_report(folder, input_file=alice)
    assert report["sample"]["name"] == "Alice"
    (mt,) = report["sections"]["lineage"]["findings"]
    assert mt["value"] == "H1a"
    assert report["sections"]["pharmacogenomics"]["status"] == "failed"
    sources = {s["manifest"] for s in report["sections"]["lineage"]["sources"]}
    assert sources == {"manifests/Alice_haplogrep.manifest.json"}

    with pytest.raises(UsageError, match=r"Alice\.cram.*Bob\.cram"):
        pr.build_report(folder)
    code, out = _cli("report", "--workspace", str(folder))
    assert code == 2


@needs_tools("samtools")
@pytest.mark.parametrize(
    "evidence", ["separate", "relatedness", "aligned_from_reads", "file_override"]
)
def test_1221_report_distinguishes_same_named_bams_by_provenance(
    tmp_path, evidence, _evidence_cache_dir
):
    folder = tmp_path / "shared"
    first, second = folder / "first", folder / "second"

    def run(*args: str) -> dict[str, Any]:
        code, output = _cli(*args, "--json")
        assert code == 0, output
        return json.loads(output)

    first_bam = str(first / "sample.bam")
    # Build the shared reads sort + info workspace once via the real CLI and
    # materialize independent per-test copies for all four evidence modes.
    cached_root, template_shared, (sorted_rel, descendant_rel) = (
        _cached_provenance_workspace(_evidence_cache_dir)
    )
    _copy_provenance_stage(
        cached_root, template_shared, folder, _PROVENANCE_STAGE1_FILES
    )
    expected = {folder / sorted_rel, folder / descendant_rel}
    descendant_manifest_name = Path(descendant_rel).name

    if evidence == "aligned_from_reads":
        expected.add(
            _manifest(
                first,
                "alignment",
                "align",
                inputs=((first / "sample.fastq.gz", "fastq_r1"),),
                outputs=((first / "sample.bam", "alignment"),),
            )
        )
    report_args = ("report", "--workspace", str(folder))
    connected = run(*report_args, "--outdir", str(tmp_path / "connected"))
    assert {Path(item["path"]) for item in connected["inputs"]} == expected

    _copy_provenance_stage(
        cached_root, template_shared, folder, _PROVENANCE_STAGE2_FILES
    )
    if evidence == "relatedness":
        _manifest(
            folder,
            "relatedness",
            "ancestry relate",
            inputs=tuple(
                (directory / "sample.bam", "input") for directory in (first, second)
            ),
        )
    elif evidence == "aligned_from_reads":
        _manifest(
            second,
            "alignment",
            "align",
            inputs=((second / "sample.fastq.gz", "fastq_r1"),),
            outputs=((second / "sample.bam", "alignment"),),
        )
    elif evidence == "file_override":
        SampleWorkspace(folder).set_overrides({"sex": "Female"}, first_bam)
    outdir = tmp_path / "report"
    report_args += ("--outdir", str(outdir))
    code, output = _cli(*report_args, "--json")
    refusal = json.loads(output)
    assert code == refusal["exit_code"] == 2
    assert refusal["error"]["kind"] == "usage"
    assert "--input" in refusal["error"]["message"]
    assert not list(outdir.glob("*.html"))
    for directory in (first, second):
        assert str(directory / "sample.bam") in refusal["error"]["message"]

    selected = run(*report_args, "--input", first_bam)
    assert {Path(item["path"]) for item in selected["inputs"]} == expected | {
        Path(first_bam)
    }
    (report_json,) = [
        Path(item["path"])
        for item in selected["outputs"]
        if item["role"] == "report_json"
    ]
    report = json.loads(report_json.read_text(encoding="utf-8"))
    assert report["sample"]["alignment"] == "first/sample.bam"
    assert [
        source["manifest"] for source in report["sections"]["overview"]["sources"]
    ] == [f"first/manifests/{descendant_manifest_name}"]


@pytest.mark.parametrize("selection", [None, "sample.bam", "calls.vcf"])
def test_1221_report_keeps_explicit_pharmcat_outside_call_lineage(tmp_path, selection):
    bam = _touch(tmp_path / "sample.bam")
    vcf = _touch(tmp_path / "calls.vcf")
    calls = _touch(tmp_path / "sample.outside.tsv", "CYP2D6\t*1/*2\n")
    cyrius = _manifest(
        tmp_path,
        "cyrius",
        "health cyp2d6",
        inputs=((bam, "input"),),
        outputs=((calls, "pharmcat_outside_call"),),
    )
    pharmcat = _manifest(
        tmp_path,
        "pharmcat",
        "health pgx",
        inputs=((vcf, "vcf_input"), (calls, "pharmcat_outside_call")),
        status="failed",
    )
    args = ("--input", str(tmp_path / selection)) if selection else ()
    code, output = _cli("report", "--workspace", str(tmp_path), "--json", *args)
    assert code == 0, output
    result = json.loads(output)
    assert {
        Path(item["path"]) for item in result["inputs"] if item["role"] == "manifest"
    } == {cyrius, pharmcat}


def test_in_a_workspace_runs_on_another_alignment_stay_out(tmp_path):
    folder = _two_people(tmp_path / "genome")
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    outside_vcf = _touch(folder / "from_a_lab.vcf.gz")  # the same person's
    _manifest(
        folder,
        "lab_clinvar",
        "annotate clinvar",
        inputs=((outside_vcf, "vcf_input"),),
        status="failed",
        error="bcftools failed",
    )
    report = pr.build_report(folder, input_file=folder / "Alice.cram")
    assert [f["value"] for f in pr.findings(report)] == ["H1a"]
    assert report["sections"]["clinvar"]["status"] == "failed"


def test_failed_pharmcat_and_clinvar_runs_show_their_errors(sample):
    vcf = sample / "HG002.vcf.gz"
    for name, command in (("pgx", "health pgx"), ("cv", "annotate clinvar")):
        _manifest(
            sample,
            name,
            command,
            inputs=((vcf, "vcf_input"),),
            status="failed",
            error=f"{command} needs java",
            finished="2026-01-01T00:00:00+00:00",
        )
    (sample / "manifests" / "clinvar_pathogenic.vcf.manifest.json").unlink()
    sections = pr.build_report(sample)["sections"]
    assert sections["clinvar"]["status"] == "failed"
    assert "annotate clinvar needs java" in sections["clinvar"]["error"]
    pgx = sections["pharmacogenomics"]
    assert pgx["status"] == "ok"  # Cyrius ran
    assert "health pgx needs java" in pgx["error"]
    assert [m["command"].split()[1:3] for m in pgx["missing"]] == [
        ["health", "pgx"],
        ["health", "hla"],
    ]


def test_859_newer_failed_clinvar_attempt_is_shown_beside_the_older_evidence(
    sample, tmp_path
):
    # Issue 859: an older successful ClinVar run hid a newer failed attempt.
    results = tmp_path / "newer-failure"
    results.mkdir()
    vcf = sample / "HG002.vcf.gz"
    _manifest(
        results,
        "clinvar_pathogenic.vcf",
        "annotate clinvar",
        inputs=((vcf, "vcf_input"),),
        outputs=((results / "clinvar_pathogenic.vcf.gz", "clinvar_pathogenic"),),
        status="failed",
        error="ClinVar file not found",
        finished="2026-01-02T00:00:00+00:00",
    )
    other = _touch(tmp_path / "other.vcf.gz")
    _manifest(
        results,
        "theirs",
        "annotate clinvar",
        inputs=((other, "vcf_input"),),
        outputs=((results / "theirs.vcf.gz", "clinvar_pathogenic"),),
        status="failed",
        error="another sample's failure",
        finished="2026-02-01T00:00:00+00:00",
    )
    code, out = _cli("report", "--workspace", str(sample), "--results", str(results))
    assert code == 0, out
    assert "newer attempt failed" in out

    document = json.loads(
        (sample / "HG002_personal_report.json").read_text(encoding="utf-8")
    )
    _validate_report(document)
    clinvar = document["sections"]["clinvar"]
    assert clinvar["status"] == "ok"
    assert "BRCA2 Pathogenic" in {f["label"] for f in clinvar["findings"]}
    [source] = clinvar["sources"]
    assert (source["status"], source["finished"]) == ("ok", "2025-01-01T00:00:00+00:00")
    assert source["latest_attempt"] == {
        "command": "annotate clinvar",
        "status": "failed",
        "finished": "2026-01-02T00:00:00+00:00",
        "manifest": "../newer-failure/manifests/clinvar_pathogenic.vcf.manifest.json",
    }
    [stale] = [w for w in clinvar["warnings"] if w["code"] == "newer_attempt_failed"]
    assert "ClinVar file not found" in stale["message"]
    assert "another sample" not in json.dumps(document)
    lineage = document["sections"]["lineage"]["sources"]
    assert [s["latest_attempt"] for s in lineage] == [None]

    for page in ("HG002_personal_report.html", "HG002_personal_report.md"):
        text = (sample / page).read_text(encoding="utf-8")
        assert "Newer attempt failed:" in text
        assert "ClinVar file not found" in text
        assert "annotate clinvar (failed, 2026-01-02T00:00:00+00:00)" in text
        assert "annotate clinvar (ok, 2025-01-01T00:00:00+00:00)" in text

    manifest = json.loads(
        (sample / "manifests" / "HG002_personal_report.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert [w["details"]["section"] for w in manifest["warnings"]
            if w["code"] == "newer_attempt_failed"] == ["clinvar"]  # fmt: skip


def test_859_a_rerun_that_succeeds_after_a_failure_is_not_stale(sample):
    _manifest(
        sample,
        "cv-failed",
        "annotate clinvar",
        inputs=((sample / "HG002.vcf.gz", "vcf_input"),),
        status="failed",
        finished="2024-12-01T00:00:00+00:00",
    )
    clinvar = pr.build_report(sample)["sections"]["clinvar"]
    assert clinvar["status"] == "ok"
    assert [s["latest_attempt"] for s in clinvar["sources"]] == [None]
    assert "newer_attempt_failed" not in {w["code"] for w in clinvar["warnings"]}


def test_messages_from_runs_keep_paths_out_of_the_documents(sample, tmp_path):
    table = sample / "clinvar_pathogenic.confidence.tsv"
    elsewhere = tmp_path / "secret-home" / "ref" / "clinvar.vcf.gz"
    path = sample / "manifests" / "clinvar_pathogenic.vcf.manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["warnings"] = [
        {
            "code": "clinical_findings",
            "message": f"1 ClinVar call is low confidence; see {table}",
        }
    ]
    path.write_text(json.dumps(document), encoding="utf-8")
    _manifest(
        sample,
        "HG002_microarray",
        "microarray",
        inputs=((sample / "HG002.cram", "input"),),
        status="failed",
        error=(
            f"cannot read {elsewhere} or "
            r"C:\Users\secret-win\ref\chip.tsv or /Users/secret-mac/ref/chip.bed: no such file"
        ),
    )
    report = pr.build_report(sample)
    clinvar = report["sections"]["clinvar"]
    assert clinvar["warnings"][0]["message"].endswith(
        "see clinvar_pathogenic.confidence.tsv"
    )
    error = report["sections"]["microarray"]["error"]
    assert "cannot read clinvar.vcf.gz or chip.tsv or chip.bed: no such file" in error
    for text in (
        pr.render_html(report),
        pr.render_markdown(report),
        json.dumps(report),
    ):
        assert str(tmp_path) not in text
        assert "secret-home" not in text
        assert "secret-win" not in text
        assert "secret-mac" not in text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Windows paths (backslash, forward slash, mixed, root, trailing separator)
        (r"C:\Users\alice\sample.vcf.gz", "sample.vcf.gz"),
        ("C:/Users/alice/sample.vcf.gz", "sample.vcf.gz"),
        (r"C:\Users/alice\sample.vcf.gz", "sample.vcf.gz"),
        (r"C:\sample.vcf.gz", "sample.vcf.gz"),
        ("C:/sample.vcf.gz", "sample.vcf.gz"),
        ("C:/", "…"),
        ("C:\\", "…"),
        ("C:/Users/alice/", "…"),
        (r"C:\Users\alice" + "\\", "…"),
        (
            r"cannot read C:\Users\alice\sample.vcf.gz: no such file",
            "cannot read sample.vcf.gz: no such file",
        ),
        (r"see 'D:\data\sub\b.vcf'", "see 'b.vcf'"),
        # POSIX paths (multi-segment, trailing slash, flag assignment, quoted)
        ("/home/alice/sample.vcf.gz", "sample.vcf.gz"),
        ("/home/alice/", "…"),
        ("/tmp/", "…"),
        (
            "cannot read /home/alice/sample.vcf.gz: no such file",
            "cannot read sample.vcf.gz: no such file",
        ),
        ("--ref=/opt/refs/hg38.fa", "--ref=hg38.fa"),
        ('see "/home/alice/a.vcf"', 'see "a.vcf"'),
        # Non-paths that must stay untouched
        ("/tmp", "/tmp"),
        ("/", "/"),
        ("relative/path/file.bam", "relative/path/file.bam"),
        ("./local/file.bam", "./local/file.bam"),
        ("~/home/file.bam", "~/home/file.bam"),
        ("https://example.com/a/b/c", "https://example.com/a/b/c"),
        ("file:///home/alice/a.bam", "file:///home/alice/a.bam"),
        ("//server/share/file.bam", "//server/share/file.bam"),
        (r"fooC:\bar\baz.txt", r"fooC:\bar\baz.txt"),
        ("prefix-/a/b/c", "prefix-/a/b/c"),
        ("1/2/3", "1/2/3"),
    ],
)
def test_2311_path_scrubber_preserves_windows_and_posix_matching(raw, expected):
    assert pr._scrub_absolute_paths(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("A:/" + "\x7f" * 100_000, "\x7f" * 100_000, id="windows-del-100k"),
        pytest.param(
            "A:/" + "!x7f" * 25_000, "!x7f" * 25_000, id="windows-codeql-witness-100k"
        ),
        pytest.param(
            "/" + "\x7f" * 100_000, "/" + "\x7f" * 100_000, id="posix-single-100k"
        ),
        pytest.param("/a/" + "\x7f" * 100_000, "\x7f" * 100_000, id="posix-dir-100k"),
    ],
)
def test_2311_path_scrubber_handles_hostile_100k_inputs_linearly(raw, expected):
    start = time.perf_counter()
    actual = pr._scrub_absolute_paths(raw)
    elapsed = time.perf_counter() - start
    assert actual == expected
    assert elapsed < 0.5, f"path scrubbing took {elapsed:.3f}s on {len(raw)} chars"


def test_a_build_comes_from_the_evidence_vcf_not_stale_facts(sample):
    # the workspace thinks the input VCF is hg19; the result's header says hg38
    SampleWorkspace(sample).record(
        "build", sample / "HG002.vcf.gz", "hg19", method="old", confidence="high"
    )
    with gzip.open(
        sample / "clinvar_pathogenic.vcf.gz", "wt", encoding="utf-8"
    ) as stream:
        stream.write("##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n")
        stream.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
    clinvar = pr.build_report(sample)["sections"]["clinvar"]
    assert clinvar["build"] == "hg38"
    assert {f["gene"] for f in clinvar["findings"]} == {"BRCA2", "MUTYH"}


def test_with_only_a_vcf_the_overrides_still_apply(tmp_path):
    folder = tmp_path / "vcf-only"
    folder.mkdir()
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    vcf = _touch(folder / "me.vcf.gz")
    _manifest(folder, "me_clinvar", "annotate clinvar", inputs=((vcf, "vcf_input"),))
    SampleWorkspace(folder).set_overrides({"sex": "Female"})
    report = pr.build_report(folder)
    facts = {f["name"]: f for f in report["sections"]["overview"]["facts"]}
    assert facts["sex"]["value"] == "Female"
    assert facts["sex"]["source"] == "override"
    lineage = report["sections"]["lineage"]
    assert [m["what"] for m in lineage["missing"]] == ["mtDNA haplogroup"]


def test_a_copied_folder_reports_on_its_own_evidence(sample, tmp_path):
    copy = Path(shutil.copytree(sample, tmp_path / "copy"))
    table = copy / "clinvar_pathogenic.confidence.tsv"
    table.write_text(
        TSV_HEADER, encoding="utf-8"
    )  # the copy has no calls; the original has 4
    report = pr.build_report(copy)
    clinvar = report["sections"]["clinvar"]
    assert clinvar["counts"]["carried"] == 0
    assert clinvar["all_calls"] == "clinvar_pathogenic.confidence.tsv"
    (mt,) = report["sections"]["lineage"]["findings"]
    assert mt["evidence"]["file"] == "haplogrep_results.txt"
    warnings = [w["code"] for s in report["sections"].values() for w in s["warnings"]]
    assert "evidence_missing" not in warnings


def test_results_on_another_drive_keep_their_location(sample, tmp_path, monkeypatch):
    elsewhere = tmp_path / "D"
    elsewhere.mkdir()
    kit = _touch(elsewhere / "HG002_CombinedKit.txt")
    _manifest(
        elsewhere,
        "kit",
        "microarray",
        inputs=((sample / "HG002.cram", "input"),),
        outputs=((kit, "combined_kit"),),
    )
    relpath = os.path.relpath

    def across_drives(path: str, start: str = os.curdir) -> str:
        if str(path).startswith(str(elsewhere)):
            raise ValueError("path is on mount 'D:', start on mount 'C:'")
        return relpath(path, start)

    monkeypatch.setattr(pr.os.path, "relpath", across_drives)
    report = pr.build_report(sample, results=[elsewhere])
    (file,) = report["sections"]["microarray"]["files"]
    assert Path(file["file"]) == kit
    assert f'href="{kit.as_uri()}"' in pr.render_html(report)


def test_report_from_an_alignment_needs_no_samtools(sample, monkeypatch):
    def no_samtools(path: Any) -> None:
        raise AssertionError("report checked the alignment with samtools")

    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.input.validate_alignment_input", no_samtools
    )
    cram = sample / "HG002.cram"
    code, out = _cli("report", "-i", str(cram), "--outdir", str(sample / "out"))
    assert code == 0, out
    result = api.report.build(api.ReportParams(input=cram, outdir=sample / "out2"))
    assert result.exit_code == 0
