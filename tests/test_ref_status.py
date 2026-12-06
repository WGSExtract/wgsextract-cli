from pathlib import Path
from typing import Any

from tests.htslib_helpers import bgzip_index, needs_htslib, sam_to_bam
from wgsextract_cli import api
from wgsextract_cli.api import RefStatusParams
from wgsextract_cli.commands.ref.status import print_ref_status, ref_status_values
from wgsextract_cli.core import ancestry_reference, read_scope
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.constants import (
    BOOTSTRAP_FILENAME,
    BOOTSTRAP_URL,
    BOOTSTRAP_VERSION,
)
from wgsextract_cli.core.resource_mirrors import resources as mirror_catalog


def _status(**fields):
    return api.ref.status(RefStatusParams(**fields)).details


def test_ref_status_reports_gui_library_values(tmp_path):
    reflib = tmp_path / "reference"
    ref_dir = reflib / "downloads"
    maps_dir = reflib / "maps"
    datasets = tmp_path / "datasets"
    test_genome = datasets / "wgsextract-benchmark-hg19-mini"
    ref_dir.mkdir(parents=True)
    maps_dir.mkdir()
    test_genome.mkdir(parents=True)

    (ref_dir / "genes_hg19.tsv").write_text("gene\n", encoding="utf-8")
    (ref_dir / "genes_hg38.tsv").write_text("gene\n", encoding="utf-8")
    (ref_dir / "All_SNPs_hg19_ref.tab.gz").write_text("snps\n", encoding="utf-8")
    (reflib / ".bootstrap-0.2.0").write_text("sha\n", encoding="utf-8")  # finished
    (reflib / "aadr").mkdir()
    (reflib / "aadr" / "v66.p1_2M.aadr.patch.PUB.snp").write_text(
        "rs1\n", encoding="utf-8"
    )
    (ref_dir / "spliceai_hg19.vcf.gz").write_text("spliceai\n", encoding="utf-8")
    (ref_dir / "alphamissense_hg19.tsv.gz").write_text("am\n", encoding="utf-8")
    (ref_dir / "pharmgkb_hg19.vcf.gz").write_text("pgkb\n", encoding="utf-8")
    (test_genome / "genome-config.toml").write_text("id = 'test'\n", encoding="utf-8")

    values = ref_status_values(
        _status(
            ref=reflib,
            mygenomes_library=datasets,
            input=tmp_path / "sample.hg19.vcf.gz",
        )
    )
    assert values["library.geneMapInstalled"] == "true"
    assert values["library.isBootstrapped"] == "true"
    assert values["library.annotationVcfInstalled"] == "true"
    assert values["library.annotationVcfReady"] == "true"
    assert values["library.spliceaiInstalled"] == "true"
    assert values["library.alphamissenseInstalled"] == "true"
    assert values["library.pharmgkbInstalled"] == "true"
    assert values["library.testGenomeInstalled"] == "true"
    assert values["library.testGenomeStatus"] == "installed"


def test_inventory_keeps_offline_resource_builds_separate(tmp_path):
    library = tmp_path / "reference"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "genes_hg38.tsv").write_text(
        "symbol\tchrom\tstart\tend\nGENE\tchr1\t7\t42\n", encoding="utf-8"
    )
    (downloads / "dbsnp_common_hg19.vcf.gz").write_bytes(b"unindexed")
    datasets = tmp_path / "datasets"

    status = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert status["managedResources"]["hg38"]["gene-map"] == "installed"
    assert status["managedResources"]["hg19"]["gene-map"] == "missing"
    assert status["managedResources"]["hg19"]["dbsnp"] == "unindexed"
    assert status["testGenome"]["status"] == "missing"
    check = _status(ref=library, verify_resource="gene-map", resource_build="hg38")
    assert check["status"] == "verified"


def test_inventory_only_reports_ancestry_reference(tmp_path: Path, monkeypatch) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    datasets = tmp_path / "datasets"

    missing = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    expected_file = library / "ancestry" / "wgsextract-ancestry-hgdp1kg-v1.npz"
    assert missing["ancestry"] == {"installed": False, "file": str(expected_file)}

    expected_file.parent.mkdir(parents=True)
    expected_file.write_bytes(b"npz")
    installed = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert installed["ancestry"] == {"installed": True, "file": str(expected_file)}

    # An explicit nonexistent --ref must report that path as unavailable rather
    # than falling back to a configured or bootstrapped default library.
    monkeypatch.setitem(settings, "reference_library", str(library))
    absent = tmp_path / "absent-library"
    unavailable = _status(ref=absent, mygenomes_library=datasets, inventory_only=True)
    assert unavailable["referenceLibrary"]["path"] == str(absent)
    assert unavailable["referenceLibrary"]["exists"] is False
    assert "ancestry" not in unavailable


def test_inventory_only_refuses_ancestry_symlink_outside_read_scope(
    tmp_path: Path, monkeypatch
) -> None:
    library = tmp_path / "reference"
    outside = tmp_path / "outside"
    datasets = tmp_path / "datasets"
    (library / "ancestry").mkdir(parents=True)
    outside.mkdir()
    secret = outside / "secret.npz"
    secret.write_bytes(b"outside")
    ancestry_file = library / "ancestry" / ancestry_reference.NAME
    ancestry_file.symlink_to(secret)

    called = False
    real_installed = ancestry_reference.installed

    def spy_installed(reflib: str | None = None) -> bool:
        nonlocal called
        called = True
        return real_installed(reflib)

    monkeypatch.setattr(ancestry_reference, "installed", spy_installed)

    with read_scope.limited_to_folders([library, datasets]):
        inventory = _status(
            ref=library, mygenomes_library=datasets, inventory_only=True
        )
        full = _status(ref=library, mygenomes_library=datasets, inventory_only=False)

    assert inventory["ancestry"] == {"installed": False, "file": str(ancestry_file)}
    assert full["ancestry"] == {"installed": False, "file": str(ancestry_file)}
    assert not called

    # Replacing the escaped symlink with a symlinked ancestry folder outside scope
    # must also be refused before probing the target.
    ancestry_file.unlink()
    (library / "ancestry").rmdir()
    outside_dir = outside / "ancestry"
    outside_dir.mkdir()
    (outside_dir / ancestry_reference.NAME).write_bytes(b"outside")
    (library / "ancestry").symlink_to(outside_dir, target_is_directory=True)

    with read_scope.limited_to_folders([library, datasets]):
        folder_escape = _status(
            ref=library, mygenomes_library=datasets, inventory_only=True
        )

    assert folder_escape["ancestry"] == {"installed": False, "file": str(ancestry_file)}
    assert not called

    # An in-scope ancestry file is still reported as installed.
    (library / "ancestry").unlink()
    (library / "ancestry").mkdir()
    ancestry_file.write_bytes(b"inside")

    with read_scope.limited_to_folders([library, datasets]):
        allowed = _status(ref=library, mygenomes_library=datasets, inventory_only=True)

    assert allowed["ancestry"] == {"installed": True, "file": str(ancestry_file)}
    assert called


def test_ref_status_bootstrap_distinguishes_installed_and_available_releases(
    tmp_path: Path,
) -> None:
    reflib = tmp_path / "reference"
    reflib.mkdir()
    datasets = tmp_path / "datasets"

    def bootstrap() -> dict[str, Any]:
        details = api.ref.status(
            RefStatusParams(ref=reflib, mygenomes_library=datasets)
        ).details
        assert details is not None
        result = details["bootstrap"]
        assert isinstance(result, dict)
        return result

    missing = bootstrap()
    assert missing["installedVersion"] is None
    assert missing["availableVersion"] == BOOTSTRAP_VERSION
    assert (
        missing["downloadBytes"]
        == mirror_catalog()[BOOTSTRAP_URL]["upstream_size_at_audit"]
        > 0
    )
    assert not missing["updateAvailable"]

    (reflib / ".bootstrap-0.0.1").touch()
    assert bootstrap()["installedVersion"] == "0.0.1"
    assert bootstrap()["updateAvailable"]

    (reflib / f".bootstrap-{BOOTSTRAP_VERSION}").touch()
    (reflib / ".bootstrap-999.0.0").mkdir()  # a directory is not an extraction marker
    assert bootstrap()["installedVersion"] == BOOTSTRAP_VERSION
    assert not bootstrap()["updateAvailable"]

    for version in ("9.9.0", "9.10.0"):
        (reflib / f".bootstrap-{version}").touch()
    assert bootstrap()["installedVersion"] == "9.10.0"
    assert not bootstrap()["updateAvailable"]

    (reflib / f"{BOOTSTRAP_FILENAME}.partial").touch()
    interrupted = bootstrap()
    assert not interrupted["installed"]
    assert interrupted["installedVersion"] is None


def test_ref_status_uses_custom_annotation_vcf_for_readiness(tmp_path):
    reflib = tmp_path / "reference"
    reflib.mkdir()
    custom_vcf = tmp_path / "custom.vcf.gz"
    custom_vcf.write_text("vcf\n", encoding="utf-8")

    status = _status(
        ref=reflib, mygenomes_library=tmp_path / "datasets", annotation_vcf=custom_vcf
    )

    assert status["annotationVcf"]["installed"] is False
    assert status["annotationVcf"]["ready"] is True
    assert status["annotationVcf"]["argument"] == str(custom_vcf)


def test_ref_status_prefers_configured_library_over_default_ref_fasta(tmp_path):
    inferred_reflib = tmp_path / "reference"
    configured_reflib = tmp_path / "configured-reference"
    genomes = inferred_reflib / "genomes"
    fasta = genomes / "hg38.fa"
    genomes.mkdir(parents=True)
    configured_reflib.mkdir()
    fasta.write_text(">chr1\nA\n", encoding="utf-8")
    old = {key: settings.get(key) for key in ("reference_library", "reference_fasta")}
    try:
        settings["reference_library"] = str(configured_reflib)
        settings["reference_fasta"] = str(fasta)
        status = _status(mygenomes_library=tmp_path / "datasets")
    finally:
        for key, value in old.items():
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value

    assert status["referenceLibrary"]["path"] == str(configured_reflib)


def test_ref_status_infers_library_from_reference_fasta(tmp_path):
    reflib = tmp_path / "reference"
    genomes = reflib / "genomes"
    fasta = genomes / "hg38.fa"
    genomes.mkdir(parents=True)
    fasta.write_text(">chr1\nA\n", encoding="utf-8")
    old_reflib = settings.get("reference_library")
    try:
        settings.pop("reference_library", None)
        status = _status(ref=fasta, mygenomes_library=tmp_path / "datasets")
    finally:
        if old_reflib is None:
            settings.pop("reference_library", None)
        else:
            settings["reference_library"] = old_reflib

    assert status["referenceLibrary"]["path"] == str(reflib)


def test_ref_status_infers_library_from_configured_fasta_in_sibling_genomes(
    tmp_path, monkeypatch
):
    reflib = tmp_path / "reference"
    reflib.mkdir()
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    fasta = genomes / "hg38.fa"
    fasta.write_text(">chr1\nA\n", encoding="utf-8")
    monkeypatch.delitem(settings, "reference_library", raising=False)
    monkeypatch.delitem(settings, "reference_genome_library", raising=False)
    monkeypatch.setitem(settings, "reference_fasta", str(fasta))

    status = _status(mygenomes_library=tmp_path / "datasets")

    assert status["referenceLibrary"]["path"] == str(reflib)
    assert status["referenceGenomeLibrary"]["path"] == str(genomes)


def test_ref_status_reports_every_annotation_vep_cache_and_genome(tmp_path, capsys):
    reflib = tmp_path / "reference"
    ref_dir = reflib / "downloads"
    ref_dir.mkdir(parents=True)
    for name in (
        "gnomad_hg38.vcf.bgz", "clinvar_hg19.vcf.gz", "revel_hg38.tsv.gz",
        "gerp_hg38.bw",
    ):  # fmt: skip
        (ref_dir / name).write_text("x", encoding="utf-8")
    (ref_dir / "gnomad_hg38.vcf.bgz.tbi").write_text("x", encoding="utf-8")
    (ref_dir / "clinvar_hg19.vcf.gz.tbi").write_text("x", encoding="utf-8")
    (reflib / "vep" / "homo_sapiens" / "116_GRCh38").mkdir(parents=True)
    genomes = reflib / "genomes"
    genomes.mkdir()
    for name in ("hg38.fa.gz", "hg19.fa.gz"):
        (genomes / name).write_text(">chr1\nA\n", encoding="utf-8")
    for ext in (".fai", ".amb", ".ann", ".bwt", ".pac", ".sa", ".0123", ".bwt.2bit.64"):
        (genomes / f"hg38.fa.gz{ext}").write_text("x", encoding="utf-8")

    params = RefStatusParams(ref=reflib, mygenomes_library=tmp_path / "g")
    status = api.ref.status(params).details

    annotations = status["annotations"]
    assert annotations["gnomad"]["hg38"]["installed"] is True
    assert annotations["clinvar"]["hg19"]["installed"] is True
    assert annotations["gerp"]["hg38"]["installed"] is True  # bigWig: self-indexed
    # Present but not tabix-indexed is not usable.
    assert annotations["revel"]["hg38"] == {
        "file": str(ref_dir / "revel_hg38.tsv.gz"),
        "installed": False,
    }
    assert annotations["phylop"]["hg19"] == {"file": "", "installed": False}
    assert "hg19" not in annotations["pharmgkb"]
    assert status["vepCache"]["versions"] == ["116_GRCh38"]
    by_name = {genome["name"]: genome for genome in status["genomes"]}
    assert by_name["hg38.fa.gz"]["bwaIndex"] is True
    assert by_name["hg38.fa.gz"]["bwaMem2Index"] is True
    assert by_name["hg19.fa.gz"]["bwaMem2Index"] is False
    assert by_name["hg19.fa.gz"]["bwaMem3Index"] is False
    assert by_name["hg19.fa.gz"]["faiIndex"] is False

    print_ref_status(status)
    printed = capsys.readouterr().out
    assert "gnomAD        missing       installed" in printed
    assert "REVEL         missing       not indexed" in printed
    assert "VEP cache: 116_GRCh38" in printed
    assert "aligner index (bwa, bwa-mem2)" in printed


@needs_htslib
def test_ref_status_is_a_query_that_writes_nothing_beside_its_input(tmp_path):
    # PR #458 review: status recorded the input's build in the genome folder's
    # wgsextract.sample.toml, and the API refused an input that isn't a valid
    # alignment, which the CLI only reads for a build hint.
    genome = tmp_path / "genome"
    genome.mkdir()
    (genome / "genome-config.toml").write_text("", encoding="utf-8")
    bam = genome / "s.bam"
    sam_to_bam(["@SQ\tSN:chr1\tLN:248956422", "@SQ\tSN:chrM\tLN:16569"], bam)
    before = sorted(p.name for p in genome.iterdir())

    assert _status(input=bam, ref=tmp_path / "reference")["build"]
    assert sorted(p.name for p in genome.iterdir()) == before

    (genome / "broken.bam").write_text("not an alignment", encoding="utf-8")
    assert _status(input=genome / "broken.bam", ref=tmp_path / "reference")


def test_ref_status_reports_a_bwa_mem2_index_without_its_0123_file(tmp_path, capsys):
    # #658 review: align maps with bwa-mem3 or wgse-bwa-mem2 0.5.0+ without
    # the .0123 file, but status reported such a reference as not indexed.
    reflib = tmp_path / "reference"
    genomes = reflib / "genomes"
    genomes.mkdir(parents=True)
    (genomes / "hs38.fa").write_text(">chr1\nA\n", encoding="utf-8")
    for ext in (".fai", ".amb", ".ann", ".pac", ".bwt.2bit.64"):
        (genomes / f"hs38.fa{ext}").write_text("x", encoding="utf-8")

    status = api.ref.status(
        RefStatusParams(ref=reflib, mygenomes_library=tmp_path / "g")
    ).details
    print_ref_status(status)

    (genome,) = status["genomes"]
    assert genome["bwaMem2Index"] is False
    assert genome["bwaMem3Index"] is True
    printed = capsys.readouterr().out
    assert "wgse-bwa-mem2 0.5.0+; bwa-mem2 needs .0123" in printed


@needs_htslib
def test_2194_inventory_reports_resource_sizes_and_verifies_resources(
    tmp_path: Path,
) -> None:
    import pytest

    library = tmp_path / "reference"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)
    datasets = tmp_path / "datasets"

    vcf = downloads / "clinvar_hg38.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    bgzip_index(vcf)
    (library / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")

    status = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert status["resourceSizes"]["clinvar"] > 0

    assert (
        _status(ref=library, verify_resource="clinvar", resource_build="hg38")["status"]
        == "verified"
    )
    assert (
        _status(ref=library, verify_resource="bootstrap", resource_build="hg38")[
            "status"
        ]
        == "verified"
    )
    with pytest.raises(api.CommandFailed, match="missing"):
        _status(ref=library, verify_resource="ancestry", resource_build="hg38")
