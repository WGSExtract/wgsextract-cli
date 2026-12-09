"""Operation-specific FASTA and support-data checks through HTTP preflight."""

import json
import time
from pathlib import Path

from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam, write_fasta
from tests.server_helpers import _serve
from wgsextract_cli.core import haplogrep_trees
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE
from wgsextract_cli.core.utils import run_command


@needs_tools("samtools")
def test_2110_batch_preflight_does_not_require_a_fasta_for_bam_coverage_or_y(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "reads.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:1\tLN:1000",
            "read\t0\t1\t20\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        bam,
    )
    run_command(["samtools", "index", bam])
    with _serve(tmp_path, [tmp_path]) as client:
        for op, requires_fasta in (
            ("info/coverage-sample", False),
            ("lineage/y", False),
            ("lineage/mt", True),
            ("ancestry/admixture", True),
        ):
            status, body = client.request(
                "POST", "/estimate", {"op": op, "params": {"input": str(bam)}}
            )
            assert status == 200
            assert (
                "reference_unconfirmed" in {r["code"] for r in body["diagnostics"]}
            ) is requires_fasta


@needs_htslib
def test_2110_preflight_identifies_missing_batch_assets_without_installing_them(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    config = get_config_path()
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    reload_settings()
    calls = tmp_path / "calls.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422,assembly=GRCh38>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    with _serve(tmp_path, [tmp_path], network="off") as client:
        for op, name in (
            ("lineage/mt", "Haplogrep tree"),
            ("lineage/y", "Yleaf"),
            ("microarray", "hg38ToHg19.over.chain.gz"),
        ):
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": op, "params": {"input": str(calls), "network": "off"}},
            )
            assert status == 200 and not body["ready"]
            errors = {r["code"]: r["message"] for r in body["diagnostics"]}
            assert name in errors["analysis_data_missing"]
        assert not list(library.iterdir())
        tree = haplogrep_trees.DEFAULT_TREE.split("@", 1)[0]
        source = haplogrep_trees.MANIFEST["trees"][tree]["url"]
        (library / CACHE_FILE).write_text(
            json.dumps({source: {"bytes": 9182, "fetched_at": time.time()}}),
            encoding="utf-8",
        )
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/mt",
                "params": {"input": str(calls), "network": "full", "download": True},
            },
        )
        assert status == 200 and not body["ready"]
        assert (
            body["download_bytes"] == 9182 and "download_bytes" not in body["unknown"]
        )
        assert body["params"]["network"] == "off"
        assert list(library.iterdir()) == [library / CACHE_FILE]

        selected = tmp_path / "other-reference"
        selected.mkdir()
        (selected / CACHE_FILE).write_text(
            json.dumps({source: {"bytes": 14520, "fetched_at": time.time()}}),
            encoding="utf-8",
        )
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/mt",
                "params": {"input": str(calls), "ref": str(selected)},
            },
        )
        assert status == 200 and body["download_bytes"] == 14520
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools")
def test_2110_mt_preflight_accepts_a_mitochondrial_fasta_for_a_whole_genome_bam(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "whole.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:1\tLN:1000",
            "@SQ\tSN:MT\tLN:16569",
            "read\t0\tMT\t20\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        bam,
    )
    run_command(["samtools", "index", bam])
    mito = write_fasta(tmp_path / "mito.fa", {"MT": "A" * 16569})
    with _serve(tmp_path, [tmp_path]) as client:
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/mt",
                "params": {"input": str(bam), "ref": str(mito)},
            },
        )
        assert status == 200
        assert not {"reference_unconfirmed", "reference_mismatch"} & {
            row["code"] for row in body["diagnostics"]
        }


@needs_htslib
def test_2110_a_y_vcf_rejects_a_disjoint_fasta_and_accepts_a_contig_alias(
    tmp_path: Path,
) -> None:
    calls = tmp_path / "y.vcf"
    calls.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=Y,length=300>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nY\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    # #2291: the worker uses the only FASTA beside the input, once a library is set.
    (tmp_path / "refs").mkdir()
    with get_config_path().open("a", encoding="utf-8") as settings_file:
        settings_file.write(
            f"\nreference_library = {json.dumps(str(tmp_path / 'refs'))}\n"
        )
    reload_settings()
    mito = write_fasta(tmp_path / "mito.fa", {"MT": "A" * 300})
    with _serve(tmp_path, [tmp_path]) as client:

        def diagnostics() -> set[str]:
            status, body = client.request(
                "POST",
                "/estimate",
                {"op": "lineage/y", "params": {"input": str(calls)}},
            )
            assert status == 200
            return {row["code"] for row in body["diagnostics"]}

        assert "reference_mismatch" in diagnostics()
        mito.unlink()
        write_fasta(tmp_path / "paternal.fa", {"chrY": "A" * 300})
        assert not {"reference_unconfirmed", "reference_mismatch"} & diagnostics()


def _buildless_y_vcf_estimate(tmp_path: Path, chr_y: int) -> list[dict[str, str]]:
    """lineage/y's /estimate for a VCF whose only ##contig is chrY (no build
    in its header), with only hg38 installed."""
    library = tmp_path / "refs"
    library.mkdir()
    hg38 = library / REF_GENOME_FILENAMES["hg38"]
    hg38.write_text(">chr1\nACGT\n", encoding="utf-8")
    lengths = {"chr1": 248956422, "chrY": 57227415}
    Path(f"{hg38}.fai").write_text(
        "".join(f"{name}\t{ln}\t6\t60\t61\n" for name, ln in lengths.items()),
        encoding="utf-8",
    )
    Path(reference_dict_path(hg38)).write_text(
        "".join(f"@SQ\tSN:{name}\tLN:{ln}\n" for name, ln in lengths.items()),
        encoding="utf-8",
    )
    calls = tmp_path / "y.vcf"
    calls.write_text(
        f"##fileformat=VCFv4.2\n##contig=<ID=chrY,length={chr_y}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrY\t2781480\t.\tG\tA\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    with get_config_path().open("a", encoding="utf-8") as settings_file:
        settings_file.write(f"\nreference_library = {json.dumps(str(library))}\n")
    reload_settings()
    with _serve(tmp_path, [tmp_path]) as client:
        status, body = client.request(
            "POST",
            "/estimate",
            {"op": "lineage/y", "params": {"input": str(calls)}},
        )
    assert status == 200
    return [
        row
        for row in body["diagnostics"]
        if row["code"].startswith(("reference_", "assembly_mismatch"))
    ]


@needs_tools("bcftools")
def test_2291_a_buildless_hg19_y_vcf_is_checked_against_the_guessed_hg38_fasta(
    tmp_path: Path,
) -> None:
    # hg19's chrY: execution keeps hg38, as nothing it reads names hg19.
    rows = _buildless_y_vcf_estimate(tmp_path, 59373566)

    assert {(row["code"], row["severity"]) for row in rows} == {
        ("reference_unconfirmed", "warning"),
        ("reference_mismatch", "error"),
    }


@needs_tools("bcftools")
def test_2291_a_buildless_y_vcf_fitting_the_guessed_fasta_only_warns(
    tmp_path: Path,
) -> None:
    rows = _buildless_y_vcf_estimate(tmp_path, 57227415)

    assert [(row["code"], row["severity"]) for row in rows] == [
        ("reference_unconfirmed", "warning")
    ]
    assert "needs the VCF's records" in rows[0]["message"]
    assert rows[0]["path"].endswith(REF_GENOME_FILENAMES["hg38"])
