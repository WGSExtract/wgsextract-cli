import csv
import gzip
import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.test_cohort import (
    _binding,
    _ensure_beacon_cohort_template,
    _vcf,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.api.cohort import CohortExportBurdenParams, export_burden
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.results import fingerprint
from wgsextract_cli.core.utils import run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)


def _write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return _binding(path)


@pytest.fixture(scope="module")
def _burden_template_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "cohort-burden")
    entry = cache_dir / "template"
    marker = entry / "complete"
    if marker.is_file():
        return entry
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if marker.is_file():
            return entry
        staging = cache_dir / f"template-staging.{os.getpid()}"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        try:
            beacon_dir = _ensure_beacon_cohort_template(tmp_path_factory)
            for item in beacon_dir.iterdir():
                if item.is_file():
                    shutil.copy2(item, staging / item.name)
            beacon_manifest = staging / "secret-beacon.cohort.json"
            document = json.loads(beacon_manifest.read_text(encoding="utf-8"))
            participants = document["participants"]
            reference = staging / document["reference"]["path"]
            index = staging / document["reference_index"]["path"]
            # Use binary LF write_bytes for .fai-indexed FASTA cross-platform safety.
            reference.write_bytes(
                reference.read_bytes()
                + b">chr10\n"
                + b"A" * 50
                + b"\n>chr2\n"
                + b"A" * 50
                + b"\n"
            )
            index.unlink()
            run_command(["samtools", "faidx", reference])
            document["reference"], document["reference_index"] = (
                _binding(reference),
                _binding(index),
            )

            joint = staging / participants[0]["variants"]["path"]
            lookalike = f"{joint.stem}_{participants[0]['sample']}"
            extra_contigs = (
                "##contig=<ID=chr10,length=50>\n##contig=<ID=chr2,length=50>\n"
            )
            joint_text = joint.read_text(encoding="utf-8").replace(
                "#CHROM", extra_contigs + "#CHROM"
            )
            joint.write_text(
                joint_text.replace(participants[-1]["sample"], lookalike)
                + "".join(
                    f"{chrom}\t10\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t"
                    "0/1:20:60\t0/0:20:60\t0/0:20:60\t0/0:20:60\t0/0:20:60\n"
                    for chrom in ("chr10", "chr2")
                ),
                encoding="utf-8",
                newline="\n",
            )
            with gzip.open(
                staging / participants[0]["evidence"]["path"], "rt", encoding="utf-8"
            ) as stream:
                evidence = stream.read().replace("#CHROM", extra_contigs + "#CHROM")
            all_evidence = staging / "secret-burden-evidence.g.vcf"
            all_evidence.write_text(
                evidence
                + "".join(
                    evidence.splitlines()[-1].replace("chr1\t", f"{chrom}\t", 1) + "\n"
                    for chrom in ("chr10", "chr2")
                ),
                encoding="utf-8",
                newline="\n",
            )
            evidence_binding = _binding(Path(bgzip_index(all_evidence)))
            for participant in participants:
                participant["variants"] = _binding(joint)
                participant["evidence"] = evidence_binding
            # A rejected explicit call must not fall back to reference evidence.
            participants[-1]["variants"] = _binding(
                _vcf(
                    staging / "secret-individual.vcf",
                    participants[-1]["sample"],
                    "chr1\t11\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t0/0:1:60\n",
                )
            )
            variant_digests: dict[str, str] = {}
            for i, person in enumerate(participants):
                rel = person["variants"]["path"]
                source = staging / rel
                sample = person["sample"]
                digest = variant_digests.setdefault(rel, fingerprint(source))
                person["ancestry"] = _write_json(
                    staging / f"secret-ancestry-{i}.json",
                    {
                        "command": "ancestry admixture",
                        "status": "ok",
                        "provenance": {"params": {"sample": sample}},
                        "inputs": [
                            {"role": "input", "fingerprint": digest},
                            {
                                "role": "ancestry_reference",
                                "fingerprint": "wgse-fp1:" + "a" * 64,
                            },
                        ],
                        "metrics": {
                            "ancestry_build": "hg38",
                            "ancestry_reference_version": "v-test",
                            "ancestry_pca_sites_fraction": 0.75,
                            **{
                                f"ancestry_pc{pc}": (i - 2) * pc / 10
                                for pc in range(1, 11)
                            },
                        },
                    },
                )
            pairs = staging / "secret-relate.pairs.tsv"
            pairs.write_text(
                "sample_a\tsample_b\trelationship\trelatedness\tflagged\n",
                encoding="utf-8",
                newline="\n",
            )
            masks = staging / "secret-masks.json"
            _write_json(
                masks,
                {
                    "schema": "wgsextract.burden_masks/1",
                    "assembly": "GRCh38",
                    "annotation_version": "fixture",
                    "masks": {
                        "Coding": ["LoF", "Missense", "Uncallable"],
                        "Empty": ["Uncallable"],
                    },
                    "variants": [
                        {
                            "chrom": chrom,
                            "pos": pos,
                            "ref": "A",
                            "alt": alt,
                            "gene": gene,
                            "category": category,
                        }
                        for chrom, pos, alt, gene, category in (
                            ("chr1", 10, "C", "Gene1", "LoF"),
                            ("chr1", 10, "G", "Gene1", "Missense"),
                            ("chr1", 10, "G", "Gene2", "LoF"),
                            ("chr1", 11, "G", "Gene2", "Uncallable"),
                            ("chr1", 12, "T", "Gene2", "LoF"),
                            ("chr1", 13, "T", "Gene2", "LoF"),
                            ("chr1", 15, "G", "Gene1", "Missense"),
                            ("chr1", 21, "T", "Gene3", "LoF"),
                            ("chr10", 10, "G", "Gene10", "LoF"),
                            ("chr2", 10, "G", "GeneChr2", "LoF"),
                        )
                    ],
                },
            )
            (staging / "template_meta.json").write_text(
                json.dumps(
                    {
                        "document": document,
                        "lookalike": lookalike,
                        "joint_rel": joint.name,
                        "variant_digests": variant_digests,
                        "pairs_fp": fingerprint(pairs),
                        "pairs_binding": _binding(pairs),
                    }
                ),
                encoding="utf-8",
            )
            (staging / "complete").touch()
            if entry.exists():
                shutil.rmtree(entry)
            staging.rename(entry)
            return entry
        finally:
            shutil.rmtree(staging, ignore_errors=True)


@pytest.fixture()
def burden_cohort(_burden_template_dir: Path, tmp_path: Path):
    for item in _burden_template_dir.iterdir():
        if item.is_file() and item.name not in {"complete", "template_meta.json"}:
            shutil.copy2(item, tmp_path / item.name)
    meta = json.loads(
        (_burden_template_dir / "template_meta.json").read_text(encoding="utf-8")
    )
    document = meta["document"]
    participants = document["participants"]
    variant_digests = meta["variant_digests"]
    joint = tmp_path / meta["joint_rel"]
    lookalike = meta["lookalike"]

    relate_inputs = {}
    sample_lines = [
        "input\tsample\tsex\tsex_confidence\tcalled_sites_only\tsuperpopulation\n"
    ]
    for i, person in enumerate(participants):
        rel = person["variants"]["path"]
        source = tmp_path / rel
        sample = person["sample"]
        relate_inputs[source] = {
            "role": "input",
            "path": str(source),
            "fingerprint": variant_digests[rel],
        }
        population = ("AFR", "", "EUR", "", "")[i]
        sample_lines.append(f"{source}\t{sample}\tUnknown\tlow\tfalse\t{population}\n")
    sample_lines.append(f"{joint}\t{lookalike}\tUnknown\tlow\tfalse\tSAS\n")
    samples = tmp_path / "secret-relate.samples.tsv"
    samples.write_text("".join(sample_lines), encoding="utf-8", newline="\n")
    document["relatedness"] = {
        "result": _write_json(
            tmp_path / "secret-relate.json",
            {
                "command": "ancestry relate",
                "status": "ok",
                "inputs": list(relate_inputs.values()),
                "outputs": [
                    {"role": "relate_samples", "fingerprint": fingerprint(samples)},
                    {"role": "relate_pairs", "fingerprint": meta["pairs_fp"]},
                ],
            },
        ),
        "samples": _binding(samples),
        "pairs": meta["pairs_binding"],
    }
    manifest = tmp_path / "secret-beacon.cohort.json"
    _write_json(manifest, document)
    return manifest, document, tmp_path / "secret-masks.json"


def test_1444_burden_keeps_dosage_masks_and_verified_ancestry_in_sync(
    burden_cohort, tmp_path
):
    manifest, document, masks = burden_cohort
    participants = [p["id"] for p in document["participants"]]
    dest = tmp_path / "burden"
    dest.mkdir()
    stale_index = dest / "cohort.burden.vcf.csi"
    stale_index.write_bytes(b"stale")
    returncode, stdout, stderr = run_cli_in_process(
        [
            "cohort",
            "export-burden",
            str(manifest),
            "--masks",
            str(masks),
            "--private-handoff",
            "--outdir",
            str(dest),
            "--json",
        ]
    )
    assert returncode == 0, stderr
    assert not stale_index.exists()
    vcf = dest / "cohort.burden.vcf"
    samples = run_command(["bcftools", "query", "-l", vcf], capture_output=True)
    assert samples.stdout.splitlines() == participants
    calls = run_command(
        ["bcftools", "query", "-f", r"%ID[\t%GT]\n", vcf], capture_output=True
    )
    assert calls.stdout.splitlines() == [
        "1:10:A:C\t0/1\t1/1\t0/0\t0/0\t0/0",
        "1:10:A:G\t0/1\t0/0\t0/0\t0/0\t0/0",
        "1:12:A:T\t1/1\t0/0\t0/0\t0/0\t0/0",
        "1:15:A:G\t0/1\t0/1\t0/0\t0/0\t0/0",
        "2:10:A:G\t0/1\t0/0\t0/0\t0/0\t0/0",
        "10:10:A:G\t0/1\t0/0\t0/0\t0/0\t0/0",
    ]
    assert (dest / "cohort.burden.sets.tsv").read_text(
        encoding="utf-8"
    ).splitlines() == [
        "Gene1\t1\t10\t1:10:A:C,1:10:A:G,1:15:A:G",
        "Gene2\t1\t10\t1:10:A:G,1:12:A:T",
        "GeneChr2\t2\t10\t2:10:A:G",
        "Gene10\t10\t10\t10:10:A:G",
    ]
    assert (dest / "cohort.burden.annotations.tsv").read_text(
        encoding="utf-8"
    ).splitlines() == [
        "1:10:A:C\tGene1\tLoF",
        "1:10:A:G\tGene1\tMissense",
        "1:10:A:G\tGene2\tLoF",
        "1:12:A:T\tGene2\tLoF",
        "1:15:A:G\tGene1\tMissense",
        "2:10:A:G\tGeneChr2\tLoF",
        "10:10:A:G\tGene10\tLoF",
    ]
    assert (dest / "cohort.burden.masks.tsv").read_text(
        encoding="utf-8"
    ) == "Coding\tLoF,Missense\n"
    with (dest / "cohort.burden.covariates.tsv").open(
        encoding="utf-8", newline=""
    ) as stream:
        covars = list(csv.DictReader(stream, delimiter="\t"))
    assert [(row["FID"], row["IID"]) for row in covars] == [
        (p, p) for p in participants
    ]
    assert [row["ANCESTRY"] for row in covars] == ["AFR", "NA", "EUR", "NA", "NA"]
    assert (covars[0]["PC1"], covars[-1]["PC10"], covars[0]["PCA_OVERLAP"]) == (
        "-0.2",
        "2.0",
        "0.75",
    )
    result = json.loads(stdout)
    assert result["metrics"]["requested_variants"] == 9
    assert result["metrics"]["absent_or_out_of_scope"] == 1
    assert result["metrics"]["nonpolymorphic_or_incomplete"] == 2
    warning = next(
        w for w in result["warnings"] if w["code"] == "cohort_burden_masks_pruned"
    )
    assert warning["details"] == {"omitted_categories": 1, "omitted_masks": 1}
    assert "secret-" not in stdout + stderr + Path(result["manifest"]).read_text(
        encoding="utf-8"
    )
    if os.name == "posix":
        assert all(
            stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
            for path in dest.glob("cohort.burden.*")
        )


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        ("not-authorized", "--private-handoff"),
        ("different-panel", "incompatible reference panels"),
        ("low-overlap", "minimum PCA site overlap"),
        ("no-callable-mask", "complete, polymorphic diploid calls"),
    ],
)
def test_1444_burden_refuses_incomplete_or_unapproved_handoffs(
    burden_cohort, tmp_path, problem, expected
):
    manifest, document, masks = burden_cohort
    if problem == "different-panel":
        person = document["participants"][0]
        path = tmp_path / person["ancestry"]["path"]
        ancestry = json.loads(path.read_text(encoding="utf-8"))
        ancestry["metrics"]["ancestry_reference_version"] = "v-other"
        person["ancestry"] = _write_json(path, ancestry)
        _write_json(manifest, document)
    dest = tmp_path / "refused"
    result = export_burden(
        CohortExportBurdenParams(
            cohort_manifest=manifest,
            masks=masks,
            private_handoff=problem != "not-authorized",
            min_pca_overlap=0.8 if problem == "low-overlap" else 0.5,
            region="1:11" if problem == "no-callable-mask" else None,
            outdir=dest,
        ),
        check=False,
    )
    assert result.error is not None
    assert expected in result.error.message
    assert not list(dest.glob("cohort.burden.*"))
