import io
import sys
from pathlib import Path

from tests.htslib_helpers import needs_htslib
from wgsextract_cli import api
from wgsextract_cli.main import main


@needs_htslib
def test_delly_failed_indexing_preserves_previous_vcf_and_index(tmp_path):
    source = tmp_path / "delly.vcf"
    header = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=RDCN,Number=1,Type=Integer,Description="Copy number">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )
    row = "chr1\t100\t.\tA\tG\t100\tPASS\t.\tRDCN\t1.98\n"
    source.write_text(header + row, encoding="utf-8")
    output = tmp_path / "fixed.vcf.gz"
    params = api.VcfRepairParams(source="delly", input=source, output=output)
    api.vcf.repair(params)
    index = Path(f"{output}.tbi")
    previous = output.read_bytes(), index.read_bytes()
    source.write_text(header + row.replace("100", "200") + row, encoding="utf-8")
    result = api.vcf.repair(params, check=False)
    assert result.error is not None and "index" in result.error.message
    assert (output.read_bytes(), index.read_bytes()) == previous


@needs_htslib
def test_delly_repair_requires_an_indexable_destination(tmp_path):
    source = tmp_path / "delly.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    output = tmp_path / "fixed.vcf"
    result = api.vcf.repair(
        api.VcfRepairParams(source="delly", input=source, output=output), check=False
    )
    assert result.error is not None and ".vcf.gz" in result.error.message
    assert not output.exists()


def test_repair_vcf_file_mode_writes_repaired_vcf(tmp_path):
    input_vcf = tmp_path / "ftdna.vcf"
    input_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t100\tDP=1\t.\n",
        encoding="utf-8",
    )

    api.vcf.repair(
        api.VcfRepairParams(source="ftdna", input=input_vcf, outdir=tmp_path)
    )

    output = tmp_path / "ftdna_repaired.vcf"
    assert "DP1" in output.read_text(encoding="utf-8")


def test_repair_vcf_file_mode_defaults_to_wgse_beside_the_input(tmp_path):
    input_vcf = tmp_path / "ftdna.vcf"
    input_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t100\tDP=1\t.\n",
        encoding="utf-8",
    )

    result = api.vcf.repair(api.VcfRepairParams(source="ftdna", input=input_vcf))

    assert "DP1" in (tmp_path / "WGSEv6" / "ftdna_repaired.vcf").read_text(
        encoding="utf-8"
    )
    assert result.metrics["repaired_records"] == 1


def test_repair_vcf_config_default_input_keeps_stream_mode(tmp_path, monkeypatch):
    input_vcf = tmp_path / "configured-default.vcf"
    input_vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        f'default_input_vcf = "{input_vcf.as_posix()}"\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        sys, "stdin", io.StringIO("#CHROM\tPOS\nchr1\t5\t.\tA\tG\t9\tDP=1\t.\n")
    )
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)

    main(["--config", str(config), "vcf", "repair", "--source", "ftdna"])

    assert "DP1" in output.getvalue()
    assert not (tmp_path / "WGSEv6").exists()


def test_cancelled_vcf_repair_leaves_no_partial_output(tmp_path):
    """#481 review: cancel must stop the Python record copy, not only tools."""
    input_vcf = tmp_path / "big.vcf"
    records = "".join(f"chr1\t{i}\t.\tA\tG\t100\tDP=1\t.\n" for i in range(1, 25_001))
    input_vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + records,
        encoding="utf-8",
    )
    token = api.CancelToken()

    def cancel_once_started(event: api.ProgressEvent) -> None:
        if event.stage == "start":
            token.cancel()

    result = api.vcf.repair(
        api.VcfRepairParams(source="ftdna", input=input_vcf),
        progress=cancel_once_started,
        cancel=token,
        check=False,
    )

    assert (result.status, result.exit_code) == ("cancelled", 130)
    assert not (tmp_path / "big_repaired.vcf").exists()
    assert not (tmp_path / "WGSEv6" / "big_repaired.vcf").exists()


def test_repair_expands_home_in_api_paths(tmp_path, monkeypatch):
    """#481 review: a `~` outdir must not create a literal `~` folder."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ftdna.vcf").write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\t.\tA\tG\t100\tDP=1\t.\n",
        encoding="utf-8",
    )

    api.vcf.repair(
        api.VcfRepairParams(source="ftdna", input="~/ftdna.vcf", outdir="~/fixed")
    )

    assert "DP1" in (tmp_path / "fixed/ftdna_repaired.vcf").read_text(encoding="utf-8")
    assert not (tmp_path / "~").exists()


def test_2836_reads_repair_stream_uses_task_module(monkeypatch, tmp_path):
    from wgsextract_cli.commands.reads import repair

    sam = "@SQ\tSN:chrY\tLN:300\nA B C\t4\t*\t0\t0\t*\t*\t0\t0\tAC\tII\n"
    calls = []
    real_stream = repair.repair_bam_stream

    def capture_stream(source, target):
        calls.append(True)
        return real_stream(source, target)

    monkeypatch.setattr(repair, "repair_bam_stream", capture_stream)
    monkeypatch.setattr(sys, "stdin", io.StringIO(sam))
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")

    main(["--config", str(config), "reads", "repair"])

    assert calls == [True]
    assert output.getvalue() == sam.replace("A B C", "A:B:C")


def test_repair_stderr_tail_reads_only_a_bounded_suffix():
    from wgsextract_cli.commands._repair_common import _tail

    class BoundedRead(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 8000, "unbounded stderr read"
            return super().read(size)

    stream = BoundedRead(b"x" * 16000 + "\U0001f600".encode() * 2000)
    assert _tail(stream) == "\U0001f600" * 2000
