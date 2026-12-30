import csv
import os
import tempfile
import unittest
from pathlib import Path

import pytest

from tests.fakes.in_process_cli import run_cli_in_process, spawn_hooks_context
from tests.htslib_helpers import sam_to_bam, write_fasta
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import fast_bgzip_index_text


@pytest.fixture(autouse=True)
def _fast_batch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)


@pytest.mark.parametrize(
    "contents",
    [
        "name\néchantillon\nsecond\n",
        "name,notes,input\néchantillon," + "x" * 1024 + ",\nsecond,,\n",
    ],
    ids=["single-column", "sample-ends-mid-row"],
)
def test_1247_batch_recovers_when_dialect_sniffing_fails(tmp_path, contents):
    batch = tmp_path / "batch.tsv"
    batch.write_text(contents, encoding="utf-8-sig")

    rc, _, stderr = run_cli_in_process(
        ["workflow", "run", "--batch", str(batch), "--outdir", str(tmp_path)]
    )

    assert rc == 1
    assert (tmp_path / "échantillon").is_dir()
    assert (tmp_path / "second").is_dir()
    assert "Batch analysis failed" in stderr


@pytest.mark.parametrize("contents", ["", "name,input,vcf\n"])
def test_1247_batch_does_not_report_success_without_any_samples(tmp_path, contents):
    batch = tmp_path / "empty.csv"
    batch.write_text(contents, encoding="utf-8")
    rc, _, stderr = run_cli_in_process(
        ["workflow", "run", "--batch", str(batch), "--outdir", str(tmp_path)]
    )
    assert rc == 2
    assert "--batch" in stderr and "sample row" in stderr


class TestAnalyzeBatch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="analyze_batch_")
        self.addCleanup(self._tmp.cleanup)
        self.outdir = self._tmp.name

        self.scan_dir = os.path.join(self.outdir, "scan_dir")
        os.makedirs(self.scan_dir, exist_ok=True)

        # Create dummy sample files
        # Sample A: BAM + VCF
        os.makedirs(os.path.join(self.scan_dir, "sampleA"), exist_ok=True)
        self.sampleA_bam = os.path.join(self.scan_dir, "sampleA", "sampleA.bam")
        self.sampleA_vcf = os.path.join(self.scan_dir, "sampleA", "sampleA.vcf.gz")
        with open(self.sampleA_bam, "w", encoding="utf-8") as f:
            f.write("dummy")
        with open(self.sampleA_vcf, "w", encoding="utf-8") as f:
            f.write("dummy")

        # Sample B: CRAM
        os.makedirs(os.path.join(self.scan_dir, "sampleB"), exist_ok=True)
        self.sampleB_cram = os.path.join(self.scan_dir, "sampleB", "sampleB.cram")
        with open(self.sampleB_cram, "w", encoding="utf-8") as f:
            f.write("dummy")

    def test_batch_gen_fails_for_a_directory_without_genomes(self):
        empty = os.path.join(self.outdir, "empty")
        os.makedirs(empty, exist_ok=True)
        batch_file = os.path.join(self.outdir, "empty-batch.csv")
        rc, stdout, stderr = run_cli_in_process(
            ["workflow", "batch", "--directory", empty, "--output", batch_file]
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("No BAM, CRAM or VCF files found", stdout + stderr)
        self.assertFalse(os.path.exists(batch_file))

    def test_batch_gen(self):
        """Test generating a batch file from a directory."""
        batch_file = os.path.join(self.outdir, "batch.csv")
        args = [
            "workflow",
            "batch",
            "--directory",
            self.scan_dir,
            "--output",
            batch_file,
        ]

        rc, stdout, stderr = run_cli_in_process(args)
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(batch_file))

        with open(batch_file, encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            self.assertEqual(len(rows), 2)

            # Check sampleA
            sampleA = next(r for r in rows if r["name"] == "sampleA")
            self.assertEqual(sampleA["input"], os.path.abspath(self.sampleA_bam))
            self.assertEqual(sampleA["vcf"], os.path.abspath(self.sampleA_vcf))

            # Check sampleB
            sampleB = next(r for r in rows if r["name"] == "sampleB")
            self.assertEqual(sampleB["input"], os.path.abspath(self.sampleB_cram))
            self.assertEqual(sampleB["vcf"], "")

    def test_batch_execution_mock(self) -> None:
        """Exercise real batch dispatch, with and without a supplied VCF."""
        sample = Path(self.outdir) / "inputs"
        sample.mkdir()
        # A short synthetic chrM is ineligible for rCRS lineage calling.
        ref = write_fasta(sample / "ref.fa", {"chr1": "ACGT" * 2500, "chrM": "A" * 500})
        bam = sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:10000",
                "@SQ\tSN:chrM\tLN:500",
                "@RG\tID:rg\tSM:S",
                "r1\t0\tchr1\t100\t60\t10M\t*\t0\t0\tTACGTACGTA\tIIIIIIIIII\tRG:Z:rg",
            ],
            sample / "sample.bam",
        )
        vcf = fast_bgzip_index_text(
            sample / "sample.vcf.gz",
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chr1,length=10000>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t101\t.\tA\tG\t50\tPASS\t.\n",
        )
        batch_file = os.path.join(self.outdir, "run_batch.csv")
        with open(batch_file, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["name", "input", "vcf"])
            writer.writerow(["Sample1", bam, vcf])
            writer.writerow(["Sample2", bam, ""])

        # Run with --skip-calling to avoid needing a full ref
        args = [
            "workflow",
            "run",
            "--batch",
            batch_file,
            "--outdir",
            self.outdir,
            "--ref",
            str(ref),
            "--skip-calling",
            "--debug",
        ]

        with spawn_hooks_context(in_process_cli=True):
            rc, stdout, stderr = run_cli_in_process(args)
        self.assertEqual(rc, 0, stderr)

        # Check logs for batch processing headers
        self.assertIn("### BATCH PROCESSING: Sample1", stdout)
        self.assertIn("### BATCH PROCESSING: Sample2", stdout)
        before, after = stdout.split("### BATCH PROCESSING: Sample2", 1)
        self.assertIn("Processing Input VCFs (1 files)", before)
        self.assertNotIn("Processing Input VCFs", after)

        # Check that output directories were created
        self.assertTrue(os.path.exists(os.path.join(self.outdir, "Sample1")))
        self.assertTrue(os.path.exists(os.path.join(self.outdir, "Sample2")))


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("filename", ["a,b.vcf", "a;b.vcf"])
def test_generated_batch_roundtrips_vcf_punctuation(tmp_path, monkeypatch, filename):
    from wgsextract_cli.api import WorkflowBatchParams
    from wgsextract_cli.commands.workflow import run

    scan = tmp_path / "scan"
    scan.mkdir()
    vcf = scan / filename
    vcf.write_text("##fileformat=VCFv4.2\n")
    batch = tmp_path / "batch.csv"
    run.run_batch_gen(WorkflowBatchParams(directory=scan, output=batch))
    observed = []
    monkeypatch.setattr(run, "cmd_comprehensive", observed.append)
    run.run_batch_comprehensive(
        run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
    )
    assert [job.vcf_inputs for job in observed] == [(str(vcf),)]


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("prefix_rows", [0, 80], ids=["first-row", "after-preview"])
def test_batch_json_vcfs_preserve_csv_quoting(
    tmp_path, monkeypatch, line_ending, prefix_rows
):
    import json

    from wgsextract_cli.commands.workflow import run

    batch = tmp_path / "batch.csv"
    paths = [str(tmp_path / "Jane_Doe.vcf.gz"), str(tmp_path / "a,b.vcf")]
    with batch.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator=line_ending)
        writer.writerow(["name", "input", "vcf"])
        for index in range(prefix_rows):
            writer.writerow([f"preceding-sample-{index}", "", "ordinary.vcf"])
        writer.writerow(["renamed-sample", "", json.dumps(paths)])
    observed = []
    monkeypatch.setattr(run, "cmd_comprehensive", observed.append)
    run.run_batch_comprehensive(
        run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
    )
    assert observed[-1].vcf_inputs == tuple(paths)


@pytest.mark.parametrize("delimiter", [",", "\t"], ids=["csv", "tsv"])
def test_batch_reader_preserves_comma_folders_and_bom(tmp_path, monkeypatch, delimiter):
    import json

    from wgsextract_cli.commands.workflow import run

    batch = tmp_path / "batch.csv"
    paths = [str(tmp_path / "Doe, Jane" / f"person-{index}.vcf") for index in range(2)]
    with batch.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter)
        writer.writerow(["name", "input", "vcf"])
        for index, path in enumerate(paths):
            writer.writerow([f"renamed-{index}", "", json.dumps([path])])
    observed = []
    monkeypatch.setattr(run, "cmd_comprehensive", observed.append)
    run.run_batch_comprehensive(
        run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
    )
    assert [job.vcf_inputs for job in observed] == [(path,) for path in paths]


@pytest.mark.parametrize(
    "contents",
    [
        "name, input, vcf\nA, /data/a.bam, \n",
        "name,input,vcf\nA,/data/a.bam\n",
        "name,input,VCF(s),\nA,/data/a.bam,,\n",
        "name,input,notes,notes\nA,/data/a.bam,one,two\n",
    ],
    ids=["spaces", "short-row", "punctuation-and-empty-extra", "duplicate-extra"],
)
def test_handwritten_batch_keeps_compatible_inputs(tmp_path, monkeypatch, contents):
    from wgsextract_cli.commands.workflow import run

    batch = tmp_path / "handwritten.csv"
    batch.write_text(contents, encoding="utf-8")
    observed = []
    monkeypatch.setattr(run, "cmd_comprehensive", observed.append)
    run.run_batch_comprehensive(
        run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
    )
    assert len(observed) == 1
    assert observed[0].input == "/data/a.bam"
    assert observed[0].vcf_inputs == ()


@pytest.mark.parametrize(
    "contents",
    [
        "name input vcf\nA /data/a.bam /data/a.vcf\n",
        "name,sample,input\nA,B,/data/a.bam\n",
        "name\nA\t/data/a.bam\n",
        "name\nA,/data/a.bam\n",
        "input\n/data/a.bam,/data/b.bam\n",
        "name,input\nPrivateName," + "x" * (csv.field_size_limit() + 1),
        'name,input\nPrivateName,"unterminated\n',
    ],
    ids=[
        "space-header",
        "ambiguous-name-columns",
        "single-column-with-delimiter",
        "single-name-column-with-extra-csv-field",
        "single-input-column-with-extra-csv-field",
        "oversized-field",
        "broken-quoting",
    ],
)
def test_ambiguous_batch_has_clear_error(tmp_path, contents):
    from wgsextract_cli.commands.workflow import run
    from wgsextract_cli.core.utils import UsageError

    batch = tmp_path / "ambiguous.csv"
    batch.write_text(contents, encoding="utf-8")
    with pytest.raises(UsageError, match="comma- or tab-separated.*header"):
        run.run_batch_comprehensive(
            run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
        )


def test_batch_rejects_more_than_16_mb_before_csv_parsing(tmp_path):
    from wgsextract_cli.commands.workflow import run
    from wgsextract_cli.core.utils import UsageError

    batch = tmp_path / "large.csv"
    with batch.open("wb") as stream:
        stream.write(b"name,input\n")
        stream.truncate(16_000_001)
    with pytest.raises(UsageError, match="16 MB"):
        run.run_batch_comprehensive(
            run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
        )


@pytest.mark.parametrize(
    ("column", "cell", "expected"),
    [
        ("input", '"/data/Family, A.bam"', "/data/Family, A.bam"),
        ("input", "/data/A;B.bam", "/data/A;B.bam"),
        ("name", '"Family, A"', "Family, A"),
        ("name", "Family; A", "Family; A"),
    ],
    ids=["quoted-comma-path", "semicolon-path", "quoted-comma-name", "semicolon-name"],
)
def test_single_column_batch_preserves_punctuation(
    tmp_path, monkeypatch, column, cell, expected
):
    from wgsextract_cli.commands.workflow import run
    from wgsextract_cli.core.workflow_batch import read_batch_csv

    batch = tmp_path / "single.csv"
    batch.write_text(f"{column}\n{cell}\n", encoding="utf-8")
    parsed = read_batch_csv(batch)
    assert parsed.confident
    assert parsed.headers == [column]
    assert parsed.rows == [[expected]]
    observed = []
    monkeypatch.setattr(run, "cmd_comprehensive", observed.append)
    run.run_batch_comprehensive(
        run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
    )
    assert len(observed) == 1
    assert observed[0].input == (expected if column == "input" else None)
    assert Path(observed[0].outdir).name == (
        expected if column == "name" else "sample1"
    )


def test_single_vcf_column_accepts_legacy_semicolon_list(tmp_path, monkeypatch):
    from wgsextract_cli.commands.workflow import run

    batch = tmp_path / "single.csv"
    batch.write_text("vcf\n/data/a.vcf;/data/b.vcf\n", encoding="utf-8")
    observed = []
    monkeypatch.setattr(run, "cmd_comprehensive", observed.append)
    run.run_batch_comprehensive(
        run.AnalyzeJob(outdir=str(tmp_path / "out")), str(batch)
    )
    assert observed[0].vcf_inputs == ("/data/a.vcf", "/data/b.vcf")
