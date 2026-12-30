import gzip
import io
import json
import shutil
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import ybrowse
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def mini_snapshot(path: Path, rows: list[str] | None = None) -> Path:
    # Synthetic metadata/alleles only; never an upstream dataset or its samples.
    path.write_text(
        "##fileformat=VCFv4.2\n"
        "##source=SYNTHETIC_TEST_NOT_YBROWSE_DATA\n"
        f'##copyright="{ybrowse.COPYRIGHT}"\n'
        f"##contig=<ID=chrY,length={ybrowse.Y_LENGTH}>\n"
        '##INFO=<ID=AA,Number=1,Type=String,Description="Synthetic ancestral allele">\n'
        '##INFO=<ID=HG,Number=1,Type=String,Description="Synthetic HG">\n'
        '##INFO=<ID=ISOGG,Number=1,Type=String,Description="Synthetic ISOGG">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Synthetic GT">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSYNTHETIC\n"
        + "\n".join(
            rows
            if rows is not None
            else [
                "chrY\t11\tSYN_C\tA\tC\t.\t.\tHG=R-C;ISOGG=R1;AA=A\tGT\t0",
                "chrY\t11\tSYN_ALIAS\tA\tC\t.\t.\tHG=R-C2;ISOGG=R2;AA=A\tGT\t0",
                "chrY\t11\tSYN_G\tA\tG\t.\t.\tHG=R-G;AA=A\tGT\t1",
                "chrY\t21\tSYN_T\tA\tT\t.\t.\tHG=R-T;AA=T\tGT\t1",
                "chrY\t31\tSYN_MISSING\tA\tG\t.\t.\tHG=R-MISSING;AA=A\tGT\t1",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


@needs_htslib
@pytest.mark.parametrize("compressed", [False, True])
def test_install_strips_samples_aggregates_only_matching_alleles_and_detects_corruption(
    tmp_path, compressed
):
    source = mini_snapshot(tmp_path / "mini.vcf")
    if compressed:
        zipped = source.with_suffix(".vcf.gz")
        zipped.write_bytes(gzip.compress(source.read_bytes()))
        source = zipped
    library = tmp_path / "library"
    installed = ybrowse.install_snapshot(library, source)
    with gzip.open(installed / "sites.vcf.gz", "rt", encoding="utf-8") as stream:
        text = stream.read()
    assert "FORMAT" not in text and "SYNTHETIC" not in text
    assert f'##copyright="{ybrowse.COPYRIGHT}"' in text
    records = [
        line.split("\t") for line in text.splitlines() if not line.startswith("#")
    ]
    assert records[0][2] == "SYN_ALIAS;SYN_C"
    assert records[0][7] == "HG=R-C,R-C2;ISOGG=R1,R2;AA=A"
    assert records[1][2] == "SYN_G" and records[1][7] == "HG=R-G;AA=A"
    manifest = json.loads((installed / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["source_kind"] == "user-supplied"
    assert manifest["source_records"] == 5 and manifest["snp_alleles"] == 4
    assert manifest["copyright"] == ybrowse.COPYRIGHT
    assert ybrowse.installed_snapshot(library)[0] == installed
    (installed / "targets.tsv.gz").write_bytes(b"corrupt")
    with pytest.raises(WGSExtractError, match="checksum"):
        ybrowse.installed_snapshot(library)
    ybrowse.install_snapshot(library, source)
    assert ybrowse.installed_snapshot(library)[0] == installed


@needs_htslib
def test_replaced_local_snapshot_cannot_change_installed_identity(
    tmp_path, monkeypatch
):
    source = mini_snapshot(tmp_path / "source.vcf")
    original = ybrowse.file_sha256(source)
    replacement = mini_snapshot(
        tmp_path / "replacement.vcf", ["chrY\t42\tSECOND\tA\tC\t.\t.\t.\tGT\t1"]
    )
    compress = ybrowse.compress_resource

    def swap_source(directory):
        replacement.replace(source)
        compress(directory)

    with monkeypatch.context() as patch:
        patch.setattr(ybrowse, "compress_resource", swap_source)
        first = ybrowse.install_snapshot(tmp_path, source)
    assert first.name == original
    second = ybrowse.install_snapshot(tmp_path, source)
    with gzip.open(second / "sites.vcf.gz", "rt", encoding="utf-8") as stream:
        assert "chrY\t42\tSECOND" in stream.read()


def test_invalid_download_fails_without_replacing_installed_pointer(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        ybrowse,
        "http_response",
        lambda *a, **kw: io.BytesIO(b"not a valid vcf"),
    )
    root = tmp_path / "ybrowse" / "hg38"
    root.mkdir(parents=True)
    pointer = root / "current.json"
    pointer.write_text('{"version":"previous"}', encoding="utf-8")
    with pytest.raises(WGSExtractError, match="#CHROM|not a VCF"):
        ybrowse.install_snapshot(tmp_path)
    assert pointer.read_text(encoding="utf-8") == '{"version":"previous"}'
    assert list(root.iterdir()) == [pointer]


def test_truncated_download_fails_without_replacing_installed_pointer(
    tmp_path, monkeypatch
):
    payload = gzip.compress(mini_snapshot(tmp_path / "mini.vcf").read_bytes())

    class _TruncatedResponse(io.BytesIO):
        headers = {"Content-Length": str(len(payload) + 128)}

    monkeypatch.setattr(
        ybrowse,
        "http_response",
        lambda *a, **kw: _TruncatedResponse(payload),
    )
    root = tmp_path / "ybrowse" / "hg38"
    root.mkdir(parents=True)
    pointer = root / "current.json"
    pointer.write_text('{"version":"previous"}', encoding="utf-8")
    with pytest.raises(WGSExtractError, match="truncated"):
        ybrowse.install_snapshot(tmp_path)
    assert pointer.read_text(encoding="utf-8") == '{"version":"previous"}'
    assert list(root.iterdir()) == [pointer]


@needs_htslib
def test_daily_upstream_download_with_new_hash_installs_cleanly(tmp_path, monkeypatch):
    payload = gzip.compress(mini_snapshot(tmp_path / "daily.vcf").read_bytes())

    class _DailyResponse(io.BytesIO):
        headers = {"Content-Length": str(len(payload))}

    monkeypatch.setattr(
        ybrowse,
        "http_response",
        lambda *a, **kw: _DailyResponse(payload),
    )
    library = tmp_path / "library"
    installed = ybrowse.install_snapshot(library)
    manifest = json.loads((installed / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["source_kind"] == "verified-download"
    assert manifest["snp_alleles"] == 4
    assert ybrowse.installed_snapshot(library)[0] == installed


@pytest.mark.parametrize(
    "change,error",
    [
        (("57227415", "59373566"), "GRCh37/T2T"),
        ((ybrowse.COPYRIGHT, "Unlicensed"), "copyright"),
        (("##INFO=<ID=HG,", "##INFO=<ID=OTHER,"), "INFO/HG"),
        (("ID=HG,Number=1", "ID=HG,Number=A"), "allele-indexed INFO/HG"),
        (("chrY\t11", "chr1\t11"), "only Y"),
    ],
)
def test_bad_snapshot_headers_and_coordinates_fail(tmp_path, change, error):
    source = mini_snapshot(tmp_path / "mini.vcf")
    source.write_text(
        source.read_text(encoding="utf-8").replace(*change), encoding="utf-8"
    )
    with pytest.raises(WGSExtractError, match=error):
        ybrowse.install_snapshot(tmp_path / "library", source)
    assert not (tmp_path / "library/ybrowse/hg38/current.json").exists()


def y_reference(
    path: Path, name: str = "chrY", masked: tuple[tuple[int, int], ...] = ()
) -> Path:
    """An all-A GRCh38-length chrY; ``masked`` 1-based inclusive windows (all
    within the first 100 kb) are N, as hs38 masks the chrY PARs."""
    first = bytearray(b"A" * 100_000)
    for start, end in masked:
        first[start - 1 : end] = b"N" * (end - start + 1)
    line = "A" * 100_000 + "\n"
    remaining = ybrowse.Y_LENGTH - 100_000
    full_lines, tail = divmod(remaining, 100_000)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(f">{name}\n{first.decode()}\n")
        if full_lines:
            stream.write(line * full_lines)
        if tail:
            stream.write("A" * tail + "\n")
    # Every line is 100,000 bases + '\n' (100,001 bytes), matching `samtools faidx`.
    Path(f"{path}.fai").write_text(
        f"{name}\t{ybrowse.Y_LENGTH}\t{len(name) + 2}\t100000\t100001\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _read_vcf_gz(path: Path) -> tuple[str, list[list[str]]]:
    header_lines: list[str] = []
    rows: list[list[str]] = []
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if line.startswith("#"):
                header_lines.append(line)
            else:
                rows.append(line.rstrip("\n").split("\t"))
    return "".join(header_lines), rows


def _info_field(info: str, key: str) -> str:
    prefix = f"{key}="
    for item in info.split(";"):
        if item.startswith(prefix):
            return item[len(prefix) :]
    return "."


@pytest.fixture(scope="module")
def _synthetic_y_by_name(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, tuple[Path, str, str]]:
    root = tmp_path_factory.mktemp("ybrowse-synthetic")
    out: dict[str, tuple[Path, str, str]] = {}
    for name in ("chrY", "Y"):
        folder = root / name
        folder.mkdir()
        reference = y_reference(folder / "ref.fa", name)
        lines = [f"@SQ\tSN:{name}\tLN:{ybrowse.Y_LENGTH}"]
        for i in range(30):
            lines.append(
                f"r{i}\t{16 if i % 2 else 0}\t{name}\t11\t60\t20M\t*\t0\t0"
                "\tCAAAGAAAAAAAAAAAAAAA\tIIIIIIIIIIIIIIIIIIII"
            )
        bam = sam_to_bam(lines, folder / "sample.bam")
        out[name] = (reference, bam, name)
    return out


@pytest.fixture(scope="module")
def _installed_mini_library(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("ybrowse-mini-lib")
    library = root / "library"
    ybrowse.install_snapshot(library, mini_snapshot(root / "mini.vcf"))
    return library


@pytest.fixture
def synthetic_y(_synthetic_y_by_name, request):
    name = getattr(request, "param", "chrY")
    return _synthetic_y_by_name[name]


@needs_htslib
@pytest.mark.parametrize("synthetic_y", ["chrY", "Y"], indirect=True)
@pytest.mark.parametrize("command", ["call y", "reads region"])
def test_actual_targeted_call_preserves_called_gt_and_allele_specific_names(
    tmp_path, synthetic_y, _installed_mini_library, monkeypatch, command
):
    reference, bam, name = synthetic_y
    library = tmp_path / "library"
    monkeypatch.setitem(settings, "reference_library", str(library))
    if command == "call y" and name == "chrY":
        run_wgsextract(
            "data",
            "get",
            "ybrowse",
            "--snapshot",
            str(mini_snapshot(tmp_path / "mini.vcf")),
            "--ref",
            str(library),
        )
    else:
        shutil.copytree(_installed_mini_library, library)
    out = tmp_path / "output"
    options = ["--ybrowse", "--input", bam, "--ref", str(reference),
               "--outdir", str(out), "--threads", "2"]  # fmt: skip
    if command == "call y":
        run_wgsextract("call", "y", *options)
    else:
        # With a FASTA too, its calls stay temporary: the yBrowse VCF is the VCF.
        run_wgsextract(
            "reads", "region", "--target", "y", "--formats", "vcf,fasta", *options
        )
    output = out / "sample_Y_ybrowse.vcf.gz"
    header, rows = _read_vcf_gz(output)
    records = [
        f"{r[1]}\t{r[2]}\t{r[4]}\t{_info_field(r[7], 'HG')}\t{r[9].split(':')[0]}"
        for r in rows
    ]
    assert "11\tSYN_ALIAS;SYN_C\tC\tR-C,R-C2\t1" in records
    assert "11\tSYN_G\tG\tR-G\t." in records
    assert not any(row.startswith("15\t") for row in records)
    assert all(not row.endswith("\t0") for row in records if row.startswith("31\t"))
    ancestral = [
        f"{r[1]}\t{r[2]}\t{_info_field(r[7], 'AA')}\t{r[9].split(':')[0]}" for r in rows
    ]
    assert "21\tSYN_T\tT\t0" in ancestral
    assert f'##copyright="{ybrowse.COPYRIGHT}"' in header
    assert "##ybrowse_snapshot_sha256=" in header
    assert "\tSYNTHETIC" not in header
    assert (out / "sample_Y_ybrowse.vcf.gz.tbi").exists()
    assert not (out / "sample_Y.vcf.gz").exists()
    assert not list(out.glob(".ybrowse_*"))
    if command == "call y" and name == "chrY":
        Path(str(output) + ".csi").write_bytes(b"obsolete CSI")
        Path(str(output) + ".tbi").write_bytes(b"obsolete TBI")
        run_wgsextract(
            "call",
            "y",
            "--ybrowse",
            "--input",
            bam,
            "--ref",
            str(reference),
            "--outdir",
            str(out),
            "--threads",
            "2",
        )
        assert not Path(str(output) + ".csi").exists()
        refreshed = run_command(
            [
                "bcftools",
                "query",
                "-r",
                f"{name}:11-11",
                "-f",
                "%POS\t%ID[\t%GT]\n",
                str(output),
            ],
            capture_output=True,
        ).stdout
        assert "11\tSYN_ALIAS;SYN_C\t1" in refreshed


@needs_htslib
def test_reference_mismatch_is_rejected_before_extracting_reads(
    tmp_path, synthetic_y, monkeypatch
):
    from wgsextract_cli.commands import _extract_common as extract

    reference, bam, _ = synthetic_y
    library = tmp_path / "library"
    ybrowse.install_snapshot(
        library,
        mini_snapshot(
            tmp_path / "mini.vcf", ["chrY\t11\tSYN_BAD\tC\tG\t.\t.\tHG=R-BAD\tGT\t0"]
        ),
    )
    monkeypatch.setitem(settings, "reference_library", str(library))
    monkeypatch.setattr(
        extract, "_extract_regions", lambda *a, **kw: pytest.fail("must not extract")
    )
    with pytest.raises(WGSExtractError, match="Reference allele mismatch|REF alleles"):
        run_wgsextract(
            "call",
            "y",
            "--ybrowse",
            "--input",
            bam,
            "--ref",
            str(reference),
            "--outdir",
            str(tmp_path / "output"),
        )


@needs_htslib
def test_a_bootstrap_ybrowse_vcf_is_not_used_issue_509(
    tmp_path, synthetic_y, monkeypatch
):
    """An old bootstrap's snps_hg38.vcf.gz is ignored; the user is sent to the
    opt-in install instead."""
    reference, bam, _ = synthetic_y
    library = tmp_path / "library"
    library.mkdir()
    (library / "snps_hg38.vcf.gz").write_bytes(
        mini_snapshot(tmp_path / "mini.vcf").read_bytes()
    )
    monkeypatch.setitem(settings, "reference_library", str(library))
    out = tmp_path / "output"
    with pytest.raises(WGSExtractError, match="wgsextract data get ybrowse"):
        run_wgsextract(
            "call",
            "y",
            "--ybrowse",
            "--input",
            bam,
            "--ref",
            str(reference),
            "--outdir",
            str(out),
        )
    assert not list(out.glob("*ybrowse*.vcf.gz"))


PAR_MASKED = ((1, 10), (41, 60))
PAR_SITES = [
    "chrY\t5\tSYN_PAR1\tG\tA\t.\t.\tHG=R-PAR1;AA=G\tGT\t0",
    "chrY\t50\tSYN_PAR2\tT\tC\t.\t.\tHG=R-PAR2;AA=T\tGT\t0",
]


@pytest.fixture(scope="module")
def _par_masked_inputs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    root = tmp_path_factory.mktemp("ybrowse-par-masked")
    reference = y_reference(root / "ref.fa", masked=PAR_MASKED)
    lines = [f"@SQ\tSN:chrY\tLN:{ybrowse.Y_LENGTH}"] + [
        f"r{i}\t0\tchrY\t11\t60\t20M\t*\t0\t0"
        "\tCAAAAAAAAAAAAAAAAAAA\tIIIIIIIIIIIIIIIIIIII"
        for i in range(30)
    ]
    bam = sam_to_bam(lines, root / "sample.bam")
    return reference, bam


def par_masked_run(tmp_path, monkeypatch, outside: str, shared_inputs=None):
    from wgsextract_cli.api.call import CallYParams, y

    if shared_inputs is None:
        reference = y_reference(tmp_path / "ref.fa", masked=PAR_MASKED)
        lines = [f"@SQ\tSN:chrY\tLN:{ybrowse.Y_LENGTH}"] + [
            f"r{i}\t0\tchrY\t11\t60\t20M\t*\t0\t0"
            "\tCAAAAAAAAAAAAAAAAAAA\tIIIIIIIIIIIIIIIIIIII"
            for i in range(30)
        ]
        bam = sam_to_bam(lines, tmp_path / "sample.bam")
    else:
        reference, bam = shared_inputs
    library = tmp_path / "library"
    rows = [PAR_SITES[0], outside, PAR_SITES[1]]
    ybrowse.install_snapshot(library, mini_snapshot(tmp_path / "mini.vcf", rows))
    monkeypatch.setitem(settings, "reference_library", str(library))
    out = tmp_path / "output"
    params = CallYParams(
        input=Path(bam), ref=reference, outdir=out, threads=2, ybrowse=True
    )
    return y(params, check=False), out / "sample_Y_ybrowse.vcf.gz"


@needs_htslib
def test_issue_1374_par_masked_reference_n_sites_are_excluded_and_counted(
    tmp_path, _par_masked_inputs, monkeypatch
):
    """hs38/no-alt GRCh38 mask the chrY PARs with N; yBrowse SNPs there used to
    abort the run with "Reference allele mismatch ... REF_SEQ:'N'"."""
    result, output = par_masked_run(
        tmp_path,
        monkeypatch,
        "chrY\t11\tSYN_C\tA\tC\t.\t.\tHG=R-C;AA=A\tGT\t0",
        shared_inputs=_par_masked_inputs,
    )
    assert result.status == "ok", result.error
    header, rows = _read_vcf_gz(output)
    records = [f"{r[1]}\t{r[2]}\t{r[9].split(':')[0]}" for r in rows]
    assert records == ["11\tSYN_C\t1"]
    assert "##ybrowse_excluded_reference_N_sites=2\n" in header
    (warning,) = [
        w for w in result.warnings if w.code == "ybrowse_reference_n_sites_excluded"
    ]
    assert warning.details["sites"] == 2
    manifest = json.loads(
        next(output.parent.glob("manifests/*.manifest.json")).read_text(
            encoding="utf-8"
        )
    )
    assert manifest["metrics"]["ybrowse_excluded_reference_n_sites"] == 2


@needs_htslib
def test_issue_1374_real_ref_mismatch_outside_par_still_aborts(
    tmp_path, _par_masked_inputs, monkeypatch
):
    """Skipping N-masked PAR sites must not hide a genuine A/C/G/T mismatch."""
    result, output = par_masked_run(
        tmp_path,
        monkeypatch,
        "chrY\t11\tSYN_BAD\tC\tG\t.\t.\tHG=R-BAD\tGT\t0",
        shared_inputs=_par_masked_inputs,
    )
    assert result.status == "failed"
    assert "Reference allele mismatch at chrY:11 " in str(result.error)
    assert not output.exists()


def test_concurrent_snapshot_publication_reuses_destination(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, BrokenBarrierError

    from wgsextract_cli.core.ybrowse import publish

    stages = [tmp_path / "first", tmp_path / "second"]
    for stage in stages:
        (stage / "resource").mkdir(parents=True)
        (stage / "resource" / "data").write_bytes(b"snapshot")
    ready = Barrier(2)
    rename = Path.rename

    def concurrent_rename(path, target):
        if path.name == "resource":
            try:
                ready.wait(timeout=0.5)
            except BrokenBarrierError:
                pass  # Publication is serialized once the fix is applied.
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", concurrent_rename)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(
                publish,
                tmp_path,
                stage,
                stage / "resource",
                "snapshot",
                lambda path: (path / "data").read_bytes() == b"snapshot",
            )
            for stage in stages
        ]
        assert [job.result(timeout=10) for job in jobs] == [tmp_path / "snapshot"] * 2
    assert json.loads((tmp_path / "current.json").read_text(encoding="utf-8")) == {
        "version": "snapshot"
    }


def test_faidx_read_error_reaps_child(tmp_path, monkeypatch):
    import subprocess
    import sys

    from wgsextract_cli.commands.reads import _ybrowse

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], stdout=subprocess.PIPE
    )
    proc.stdout.close()
    monkeypatch.setattr(_ybrowse, "popen", lambda *a, **kw: proc)
    try:
        with pytest.raises(ValueError):
            _ybrowse._n_runs("ref.fa", "chrY", tmp_path)
        assert proc.poll() is not None
    finally:
        proc.kill() if proc.poll() is None else None
        proc.wait()
