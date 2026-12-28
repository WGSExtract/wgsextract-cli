import gzip
import hashlib
import io
import json
import shutil
import zipfile
from pathlib import Path

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.http_server import serving
from tests.reference_fixture_helpers import reference_for_vcf
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import (
    atomic_fixture_cache,
    bgzip_index_fast,
    shared_basetemp_cache,
)
from wgsextract_cli import api
from wgsextract_cli.core import pharmgkb
from wgsextract_cli.core.pharmgkb import build_table, source_header, write_table
from wgsextract_cli.core.ref_library.download_manifest import manifest_path

_THIS_FILE = Path(__file__).resolve()
_PHARMGKB_CACHE_DIR: Path | None = None


@pytest.fixture(scope="session", autouse=True)
def _init_pharmgkb_cache(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _PHARMGKB_CACHE_DIR
    _PHARMGKB_CACHE_DIR = shared_basetemp_cache(tmp_path_factory, "pharmgkb")


@pytest.fixture(autouse=True)
def _fast_pharmgkb_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    install_cached_build_parser(monkeypatch)


def _install_cached_table(downloads_dir: Path, header: tuple[str, ...] = ()) -> None:
    downloads_dir.mkdir(parents=True, exist_ok=True)
    dest = downloads_dir / "pharmgkb_hg38.tsv.gz"
    if _PHARMGKB_CACHE_DIR is None:
        write_table(build_table(CLINICAL, VARIANTS), str(dest), header)
        return
    key = json.dumps(list(header), separators=(",", ":")).encode("utf-8")

    def build(staging: Path) -> None:
        write_table(
            build_table(CLINICAL, VARIANTS),
            str(staging / "pharmgkb_hg38.tsv.gz"),
            header,
        )

    cached = atomic_fixture_cache(
        _PHARMGKB_CACHE_DIR,
        b"pharmgkb-table-v1:" + key,
        source_files=(_THIS_FILE,),
        tools=("bgzip", "tabix"),
        names=("pharmgkb_hg38.tsv.gz", "pharmgkb_hg38.tsv.gz.tbi"),
        build=build,
    )
    shutil.copy2(cached / "pharmgkb_hg38.tsv.gz", dest)
    shutil.copy2(cached / "pharmgkb_hg38.tsv.gz.tbi", Path(f"{dest}.tbi"))


VARIANTS = (
    "Variant ID\tVariant Name\tGene IDs\tGene Symbols\tLocation\tSynonyms\n"
    "PA1\trs100\tPA9\tCYP2C19\tNC_000010.11:94761900\t"
    "12248560, NC_000010.10:g.96521657C>T, NC_000010.11:g.94761900C>T, "
    "NC_000010.11:g.94761900C>G, NG_008384.3:g.4195C>T\n"
    "PA2\trs200\tPA8\tVKORC1\tNC_000016.10:31096368\tNC_000016.10:g.31096368C>T\n"
    "PA3\trs300\tPA7\tOLD\tNC_000004.10:5000\tNC_000004.10:g.5000A>G\n"
    "PA4\trs400\t\t\t\t\n"
    "PA5\trs500\tPA6\tDEL\tNC_000001.11:97593254\t"
    "NC_000001.11:g.97593251_97593254=, NC_000001.11:g.97593254del\n"
)
CLINICAL = (
    "Clinical Annotation ID\tVariant/Haplotypes\tGene\tLevel of Evidence\t"
    "Phenotype Category\tDrug(s)\n"
    "1\trs200\tVKORC1\t1A\tDosage\twarfarin\n"
    "2\trs100\tCYP2C19\t1A\tMetabolism/PK\tclopidogrel;omeprazole\n"
    "3\trs100\tCYP2C19\t3\tToxicity\tsome drug, other=x\n"
    "4\tCYP2D6*4\tCYP2D6\t1A\tEfficacy\tcodeine\n"
    "5\trs300\tOLD\t3\tEfficacy\tx\n"
    "6\trs400\tNONE\t3\tEfficacy\ty\n"
    "7\trs500\tDEL\t3\tEfficacy\tz\n"
)
RS100 = (
    "rs100|CYP2C19|1A|Metabolism/PK|clopidogrel/omeprazole,"
    "rs100|CYP2C19|3|Toxicity|some_drug/_other:x"
)


def test_build_table_lists_each_hg38_snv_allele():
    assert build_table(CLINICAL, VARIANTS) == [
        ("chr10", 94761900, "C", "G", RS100),
        ("chr10", 94761900, "C", "T", RS100),
        ("chr16", 31096368, "C", "T", "rs200|VKORC1|1A|Dosage|warfarin"),
    ]


@needs_htslib
def test_1901_pharmgkb_reinstall_checks_archives_against_persistent_digests(
    tmp_path, monkeypatch
):
    def archive(member, text):
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as zipped:
            zipped.writestr(member, text)
        return body.getvalue()

    clinical = archive("clinical_annotations.tsv", CLINICAL)
    variants = archive("variants.tsv", VARIANTS)
    params = api.DataGetParams(dataset="pharmgkb", ref=tmp_path)
    dest = tmp_path / "downloads" / pharmgkb.DEST_NAME
    with serving(None) as server:
        server.files.update({"clinical.zip": clinical, "variants.zip": variants})
        monkeypatch.setattr(pharmgkb, "CLINICAL_URL", server.url_for("clinical.zip"))
        monkeypatch.setattr(pharmgkb, "VARIANTS_URL", server.url_for("variants.zip"))
        result = api.data.get(params)
        previous = dest.read_bytes()
        server.files["variants.zip"] = archive("variants.tsv", VARIANTS + "\n")
        with pytest.raises(api.CommandFailed, match="PharmGKB"):
            api.data.get(params)

    assert dest.read_bytes() == previous
    index = Path(f"{dest}.tbi")
    installed_records = [manifest_path(p) for p in (dest, index)]
    for path, record in zip((dest, index), installed_records, strict=True):
        assert (
            json.loads(record.read_text(encoding="utf-8"))["sha256"]
            == hashlib.sha256(path.read_bytes()).hexdigest()
        )

    manifests = [
        Path(str(w.details["manifest"]))
        for w in result.warnings
        if w.code == "download_trust_on_first_use"
    ]
    assert {
        json.loads(path.read_text(encoding="utf-8"))["sha256"]
        for path in manifests
        if path.parent == dest.parent
    } == {hashlib.sha256(body).hexdigest() for body in (clinical, variants)}

    api.data.remove(api.DataRemoveParams(dataset="pharmgkb", ref=tmp_path))
    assert not dest.exists()
    assert not any(path.exists() for path in (*manifests, *installed_records))


def test_vcf_pharmgkb_annotates_matching_alleles_only(tmp_path):
    library = tmp_path / "reflib"
    # A library resolves annotation data only alongside a genome.
    (library / "genomes").mkdir(parents=True)
    _install_cached_table(library / "downloads")
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "##contig=<ID=chr1,length=248956422>\n"
        "##contig=<ID=chr10,length=133797422>\n"
        "##contig=<ID=chr16,length=90338345>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr10\t94761900\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n"
        # A reference block spanning rs200's site, and another allele at it.
        "chr16\t31096000\t.\tG\t.\t50\tPASS\tEND=31096367\tGT\t0/0\n"
        "chr16\t31096368\t.\tC\tA\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    vcf_gz = bgzip_index_fast(vcf)
    reference_for_vcf(library / "genomes" / "hg38.fa.gz", vcf_gz)

    rc, _, stderr = run_cli_in_process(
        [
            "annotate",
            "pharmgkb",
            "--input",
            vcf_gz,
            "--ref",
            str(library),
            "--outdir",
            str(tmp_path / "out"),
        ]  # fmt: skip
    )

    assert rc == 0, stderr
    with gzip.open(
        tmp_path / "out" / "pharmgkb_annotated.vcf.gz", "rt", encoding="utf-8"
    ) as out:
        info = [
            dict(item.partition("=")[::2] for item in line.split("\t")[7].split(";"))
            for line in out
            if not line.startswith("#")
        ]
    assert [row.get("PHARMGKB") for row in info] == [RS100, None, None]
    assert info[1]["END"] == "31096367"


def _hg38_library(tmp_path, header=()):
    library = tmp_path / "reflib"
    (library / "genomes").mkdir(parents=True)
    _install_cached_table(library / "downloads", tuple(header))
    if _PHARMGKB_CACHE_DIR is not None:

        def build(staging: Path) -> None:
            vcf = staging / "sample.vcf"
            vcf.write_text(
                "##fileformat=VCFv4.2\n"
                '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
                "##contig=<ID=chr1,length=248956422>\n"
                "##contig=<ID=chr10,length=133797422>\n"
                "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
                "chr10\t94761900\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n",
                encoding="utf-8",
            )
            vcf_gz = bgzip_index_fast(vcf)
            reference_for_vcf(staging / "hg38.fa.gz", vcf_gz)

        cached = atomic_fixture_cache(
            _PHARMGKB_CACHE_DIR,
            b"hg38-chr10-sample-v2",
            source_files=(_THIS_FILE,),
            tools=("bgzip", "tabix"),
            names=(
                "sample.vcf.gz",
                "sample.vcf.gz.tbi",
                "hg38.fa.gz",
                "hg38.fa.gz.fai",
                "hg38.fa.gz.gzi",
            ),
            build=build,
        )
        vcf_gz = str(tmp_path / "sample.vcf.gz")
        shutil.copy2(cached / "sample.vcf.gz", tmp_path / "sample.vcf.gz")
        shutil.copy2(cached / "sample.vcf.gz.tbi", tmp_path / "sample.vcf.gz.tbi")
        for name in ("hg38.fa.gz", "hg38.fa.gz.fai", "hg38.fa.gz.gzi"):
            shutil.copy2(cached / name, library / "genomes" / name)
        return library, vcf_gz

    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "##contig=<ID=chr1,length=248956422>\n"
        "##contig=<ID=chr10,length=133797422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr10\t94761900\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n",
        encoding="utf-8",
    )
    vcf_gz = bgzip_index_fast(vcf)
    reference_for_vcf(library / "genomes" / "hg38.fa.gz", vcf_gz)
    return library, vcf_gz


def test_864_vcf_pharmgkb_carries_the_clinpgx_licence_into_its_outputs(tmp_path):
    """Issue #864: ClinPGx's licence and dates didn't survive into results."""
    archive = tmp_path / "clinical.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("LICENSE.txt", "CC BY-SA 4.0.\nNo sale.")
        z.writestr("CREATED_2025-07-05.txt", "")
    header = source_header(
        {"clinical_annotations": ("https://x/c.zip", str(archive))}, "2026-11-14"
    )
    library, vcf_gz = _hg38_library(tmp_path, header)

    rc, stdout, stderr = run_cli_in_process(
        [
            "annotate",
            "pharmgkb",
            "--input",
            vcf_gz,
            "--ref",
            str(library),
            "--outdir",
            str(tmp_path / "out"),
            "--json",
        ]  # fmt: skip
    )

    assert rc == 0, stderr
    source = json.loads(stdout)["details"]["pharmgkb_source"]
    assert source["clinical_annotations"] == "https://x/c.zip (created 2025-07-05)"
    assert source["retrieved"] == "2026-11-14"
    assert "CC-BY-SA-4.0" in source["license"]
    with gzip.open(
        tmp_path / "out" / "pharmgkb_annotated.vcf.gz", "rt", encoding="utf-8"
    ) as out:
        vcf_header = [line for line in out if line.startswith("##PHARMGKB_")]
    assert any(
        line.startswith("##PHARMGKB_license=CC-BY-SA-4.0") for line in vcf_header
    )
    assert not any("license_text" in line for line in vcf_header)


def test_864_vcf_pharmgkb_warns_when_the_table_records_no_licence(tmp_path):
    library, vcf_gz = _hg38_library(tmp_path)

    rc, stdout, stderr = run_cli_in_process(
        [
            "annotate",
            "pharmgkb",
            "--input",
            vcf_gz,
            "--ref",
            str(library),
            "--outdir",
            str(tmp_path / "out"),
            "--json",
        ]  # fmt: skip
    )

    assert rc == 0, stderr
    codes = {w["code"] for w in json.loads(stdout)["warnings"]}
    assert "pharmgkb_provenance_missing" in codes


def test_vcf_pharmgkb_on_grch37_says_the_data_is_grch38(tmp_path):
    library = tmp_path / "reflib"
    (library / "genomes").mkdir(parents=True)
    _install_cached_table(library / "downloads")
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "##contig=<ID=1,length=249250621>\n"
        "##contig=<ID=10,length=135534747>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "10\t96521657\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n",
        encoding="utf-8",
    )

    rc, _, stderr = run_cli_in_process(
        [
            "annotate",
            "pharmgkb",
            "--input",
            bgzip_index_fast(vcf),
            "--ref",
            str(library),
            "--outdir",
            str(tmp_path / "out"),
        ]  # fmt: skip
    )

    assert rc != 0
    assert "placed on GRCh38" in stderr
    assert "run 'data get pharmgkb'" not in stderr


def test_vcf_pharmgkb_on_grch37_without_a_library_says_the_data_is_grch38(tmp_path):
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "##contig=<ID=1,length=249250621>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "1\t1000\t.\tC\tT\t50\tPASS\t.\tGT\t1/1\n",
        encoding="utf-8",
    )

    rc, _, stderr = run_cli_in_process(
        [
            "annotate",
            "pharmgkb",
            "--input",
            bgzip_index_fast(vcf),
            "--outdir",
            str(tmp_path / "out"),
        ]  # fmt: skip
    )

    assert rc != 0
    assert "placed on GRCh38" in stderr


@pytest.mark.parametrize(
    "clinical",
    [
        CLINICAL.replace("Variant/Haplotypes", "Renamed"),
        CLINICAL.splitlines()[0] + "\n1\trs100\n",
    ],
)
def test_3157_pharmgkb_schema_error_is_value_error(clinical):
    with pytest.raises(ValueError, match="PharmGKB"):
        build_table(clinical, VARIANTS)


@needs_htslib
def test_3157_pharmgkb_legacy_directory_does_not_fail_install(tmp_path, monkeypatch):
    def archive(member, text):
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as zipped:
            zipped.writestr(member, text)
        return body.getvalue()

    legacy = tmp_path / "downloads" / "pharmgkb_hg38.zip"
    legacy.mkdir(parents=True)
    with serving(None) as server:
        server.files.update(
            {
                "clinical.zip": archive("clinical_annotations.tsv", CLINICAL),
                "variants.zip": archive("variants.tsv", VARIANTS),
            }
        )
        monkeypatch.setattr(pharmgkb, "CLINICAL_URL", server.url_for("clinical.zip"))
        monkeypatch.setattr(pharmgkb, "VARIANTS_URL", server.url_for("variants.zip"))
        result = api.data.get(api.DataGetParams(dataset="pharmgkb", ref=tmp_path))
    assert result.status == "ok"
    assert legacy.is_dir()
    assert (legacy.parent / pharmgkb.DEST_NAME).is_file()
