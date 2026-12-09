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
    regions_file = library / "ancestry" / "wgsextract-ancestry-regions-v2.npz"
    painting_file = library / "ancestry" / "wgsextract-ancestry-painting-hgdp1kg-v1.npz"
    painting = {"installed": False, "file": str(painting_file)}
    v1_file = library / "ancestry" / "wgsextract-ancestry-regions-hgdp1kg-v1.npz"
    painting_regions = {"installed": False, "file": str(v1_file)}
    assert missing["ancestry"] == {
        "installed": False,
        "file": str(expected_file),
        "regions": {"installed": False, "file": str(regions_file)},
        "painting": painting,
        "paintingRegions": painting_regions,
    }

    expected_file.parent.mkdir(parents=True)
    expected_file.write_bytes(b"npz")
    installed = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert installed["ancestry"] == {
        "installed": True,
        "file": str(expected_file),
        "regions": {"installed": False, "file": str(regions_file)},
        "painting": painting,
        "paintingRegions": painting_regions,
    }
    regions_file.write_bytes(b"npz")
    both = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert both["ancestry"]["regions"] == {"installed": True, "file": str(regions_file)}
    painting_file.write_bytes(b"npz")
    three = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert three["ancestry"]["painting"] == {
        "installed": True,
        "file": str(painting_file),
    }
    v1_file.write_bytes(b"npz")
    four = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert four["ancestry"]["paintingRegions"] == {
        "installed": True,
        "file": str(v1_file),
    }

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
    regions_file = library / "ancestry" / ancestry_reference.REGIONS_NAME
    regions_file.symlink_to(secret)

    called = False
    real_installed = ancestry_reference.installed
    real_regions_installed = ancestry_reference.regions_installed

    def spy_installed(reflib: str | None = None) -> bool:
        nonlocal called
        called = True
        return real_installed(reflib)

    def spy_regions_installed(reflib: str | None = None) -> bool:
        nonlocal called
        called = True
        return real_regions_installed(reflib)

    monkeypatch.setattr(ancestry_reference, "installed", spy_installed)
    monkeypatch.setattr(ancestry_reference, "regions_installed", spy_regions_installed)

    with read_scope.limited_to_folders([library, datasets]):
        inventory = _status(
            ref=library, mygenomes_library=datasets, inventory_only=True
        )
        full = _status(ref=library, mygenomes_library=datasets, inventory_only=False)

    expected = {
        "installed": False,
        "file": str(ancestry_file),
        "regions": {"installed": False, "file": str(regions_file)},
        "painting": {
            "installed": False,
            "file": str(library / "ancestry" / ancestry_reference.PAINTING_NAME),
        },
        "paintingRegions": {
            "installed": False,
            "file": str(
                library / "ancestry" / ancestry_reference.PAINTING_REGIONS_NAME
            ),
        },
    }
    assert inventory["ancestry"] == expected
    assert full["ancestry"] == expected
    assert not called

    # Replacing the escaped symlink with a symlinked ancestry folder outside scope
    # must also be refused before probing the target.
    ancestry_file.unlink()
    regions_file.unlink()
    (library / "ancestry").rmdir()
    outside_dir = outside / "ancestry"
    outside_dir.mkdir()
    (outside_dir / ancestry_reference.NAME).write_bytes(b"outside")
    (library / "ancestry").symlink_to(outside_dir, target_is_directory=True)

    with read_scope.limited_to_folders([library, datasets]):
        folder_escape = _status(
            ref=library, mygenomes_library=datasets, inventory_only=True
        )

    assert folder_escape["ancestry"] == expected
    assert not called

    # An in-scope ancestry file is still reported as installed.
    (library / "ancestry").unlink()
    (library / "ancestry").mkdir()
    ancestry_file.write_bytes(b"inside")

    with read_scope.limited_to_folders([library, datasets]):
        allowed = _status(ref=library, mygenomes_library=datasets, inventory_only=True)

    assert allowed["ancestry"] == {**expected, "installed": True}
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


def _populate_verified_bootstrap(library: Path, monkeypatch) -> dict[str, Path]:
    import hashlib
    from dataclasses import replace

    from wgsextract_cli.core.microarray import raw_liftover_chains
    from wgsextract_cli.core.microarray import targets as microarray_targets

    files = {
        "chm13v2-grch38.chain": b"chain 100 chr1 100 + 0 100 chr1 100 + 0 100 1\n100\n",
        "hg19-chm13v2.chain": b"chain 100 chr1 100 + 0 100 chr1 100 + 0 100 2\n100\n",
        "hg19ToHg38.over.chain.gz": b"fake-hg19-to-hg38-chain\n",
        "microarray/raw_file_templates/head/MyHeritage_V2.csv": b"RSID,CHROM,POS,RESULT\n",
        "xgen_plus_spikein.GRCh38num.bed": b"1\t10\t20\n",
        "ploidy_hg19.txt": b"* * * M 2\n",
        "ploidy_hg38.txt": b"* * * M 2\n",
    }
    created: dict[str, Path] = {}
    for rel, content in files.items():
        path = library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        created[rel] = path
    (library / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    monkeypatch.setattr(
        raw_liftover_chains,
        "CHM13_TO_GRCH38_CHAIN",
        replace(
            raw_liftover_chains.CHM13_TO_GRCH38_CHAIN,
            sha256=hashlib.sha256(files["chm13v2-grch38.chain"]).hexdigest(),
        ),
    )
    monkeypatch.setattr(
        raw_liftover_chains,
        "HG19_TO_CHM13_CHAIN",
        replace(
            raw_liftover_chains.HG19_TO_CHM13_CHAIN,
            sha256=hashlib.sha256(files["hg19-chm13v2.chain"]).hexdigest(),
        ),
    )
    monkeypatch.setattr(
        microarray_targets,
        "HG19_TO_HG38_CHAIN",
        replace(
            microarray_targets.HG19_TO_HG38_CHAIN,
            sha256=hashlib.sha256(files["hg19ToHg38.over.chain.gz"]).hexdigest(),
        ),
    )
    return created


@needs_htslib
def test_2194_inventory_reports_resource_sizes_and_verifies_resources(
    tmp_path: Path, monkeypatch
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
    _populate_verified_bootstrap(library, monkeypatch)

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


@needs_htslib
def test_2194_verify_tabix_checks_index_manifest_and_truncation(
    tmp_path: Path,
) -> None:
    import hashlib
    import json

    import pytest

    from wgsextract_cli.core.ref_library.download_manifest import (
        file_digest,
        manifest_path,
    )

    library = tmp_path / "reference"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)

    # 1) Recorded .tbi digest mismatch must fail even when the stale index is readable.
    pgkb = downloads / "pharmgkb_hg38.vcf"
    pgkb.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    pgkb_gz = Path(bgzip_index(pgkb))
    pgkb_tbi = Path(f"{pgkb_gz}.tbi")
    for path, url in (
        (pgkb_gz, "https://example.invalid/pharmgkb.vcf.gz"),
        (pgkb_tbi, "https://example.invalid/pharmgkb.vcf.gz.tbi"),
    ):
        digest, size = file_digest(path)
        manifest_path(path).write_text(
            json.dumps(
                {
                    "verification": "trust-on-first-use",
                    "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
                    "sha256": digest,
                    "size": size,
                    "etag": None,
                }
            ),
            encoding="utf-8",
        )
    assert (
        _status(ref=library, verify_resource="pharmgkb", resource_build="hg38")[
            "status"
        ]
        == "verified"
    )
    # Replace .tbi with a different valid tabix index.
    other = tmp_path / "other.vcf"
    other.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr2\t20\t.\tC\tT\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    other_gz = Path(bgzip_index(other))
    pgkb_tbi.write_bytes(Path(f"{other_gz}.tbi").read_bytes())
    with pytest.raises(api.CommandFailed, match="SHA-256"):
        _status(ref=library, verify_resource="pharmgkb", resource_build="hg38")

    # 2) Without a manifest, a truncated BGZF data file with an intact .tbi must fail.
    clinvar = downloads / "clinvar_hg38.vcf"
    clinvar.write_text(
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    clinvar_gz = Path(bgzip_index(clinvar))
    assert (
        _status(ref=library, verify_resource="clinvar", resource_build="hg38")["status"]
        == "verified"
    )
    # Strip the trailing 28-byte BGZF EOF block; tabix -l still lists chr1 from .tbi.
    clinvar_gz.write_bytes(clinvar_gz.read_bytes()[:-28])
    with pytest.raises(api.CommandFailed, match="truncated"):
        _status(ref=library, verify_resource="clinvar", resource_build="hg38")


def test_2194_verify_bootstrap_checks_support_files_and_recorded_integrity(
    tmp_path: Path, monkeypatch
) -> None:
    import json

    import pytest

    from wgsextract_cli.core.result_files import fingerprint
    from wgsextract_cli.core.results import manifest_path_for

    library = tmp_path / "reference"
    library.mkdir()
    datasets = tmp_path / "datasets"

    # Marker-only library: inventory stays fast/installed, but Verify fails.
    (library / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    inv = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert inv["bootstrap"]["installed"] is True
    with pytest.raises(api.CommandFailed, match="missing required file"):
        _status(ref=library, verify_resource="bootstrap", resource_build="hg38")

    # Complete bootstrap with pinned chains and recorded run manifest verifies cleanly.
    created = _populate_verified_bootstrap(library, monkeypatch)
    template = created["microarray/raw_file_templates/head/MyHeritage_V2.csv"]
    manifest = manifest_path_for(library / "bootstrap")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps(
            {
                "outputs": [
                    {
                        "path": str(template),
                        "role": "reference_resource",
                        "exists": True,
                        "size_bytes": template.stat().st_size,
                        "fingerprint": fingerprint(template),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert (
        _status(ref=library, verify_resource="bootstrap", resource_build="hg38")[
            "status"
        ]
        == "verified"
    )

    # Corrupted template caught by recorded bootstrap manifest integrity check.
    original_template = template.read_bytes()
    template.write_bytes(b"CORRUPTED-TEMPLATE-DATA\n")
    with pytest.raises(api.CommandFailed, match="size|digest"):
        _status(ref=library, verify_resource="bootstrap", resource_build="hg38")
    template.write_bytes(original_template)

    # Corrupted pinned chain caught offline by SHA-256 check.
    chain = created["hg19-chm13v2.chain"]
    original_chain = chain.read_bytes()
    chain.write_bytes(b"tampered-chain\n")
    with pytest.raises(api.CommandFailed, match="SHA-256"):
        _status(ref=library, verify_resource="bootstrap", resource_build="hg38")
    chain.write_bytes(original_chain)

    # Missing ploidy file fails Verify even when marker is present.
    created["ploidy_hg38.txt"].unlink()
    with pytest.raises(api.CommandFailed, match="ploidy_hg38.txt"):
        _status(ref=library, verify_resource="bootstrap", resource_build="hg38")


@needs_htslib
def test_2194_verify_gnomad_selects_requested_release(tmp_path: Path) -> None:
    import pytest

    from wgsextract_cli.core.utils import run_command

    library = tmp_path / "reference"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)

    # Install both gnomAD v4.1 (.tsv.gz) and v2.1.1 (.vcf.bgz) for hg38, plus v2.1.1 (.vcf.gz) for hg19.
    tsv_raw = tmp_path / "gnomad_hg38.tsv"
    tsv_raw.write_text(
        "#CHROM\tPOS\tREF\tALT\tAF\nchr1\t10\tA\tG\t0.1\n", encoding="utf-8"
    )
    v41_table = downloads / "gnomad_hg38.tsv.gz"
    with v41_table.open("wb") as out:
        run_command(["bgzip", "-c", str(tsv_raw)], stdout=out)
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", str(v41_table)])

    vcf_body = (
        "##fileformat=VCFv4.2\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t.\tPASS\t.\n"
    )
    hg38_vcf_src = tmp_path / "gnomad_hg38.vcf"
    hg38_vcf_src.write_text(vcf_body, encoding="utf-8")
    v211_hg38 = downloads / "gnomad_hg38.vcf.bgz"
    with v211_hg38.open("wb") as out:
        run_command(["bgzip", "-c", str(hg38_vcf_src)], stdout=out)
    run_command(["tabix", "-p", "vcf", str(v211_hg38)])

    hg19_vcf_src = downloads / "gnomad_hg19.vcf"
    hg19_vcf_src.write_text(vcf_body, encoding="utf-8")
    bgzip_index(hg19_vcf_src)

    assert (
        _status(
            ref=library,
            verify_resource="gnomad",
            resource_build="hg38",
            resource_release="4.1",
        )["release"]
        == "4.1"
    )
    assert (
        _status(
            ref=library,
            verify_resource="gnomad",
            resource_build="hg38",
            resource_release="2.1.1",
        )["release"]
        == "2.1.1"
    )
    assert (
        _status(
            ref=library,
            verify_resource="gnomad",
            resource_build="hg19",
            resource_release="2.1.1",
        )["status"]
        == "verified"
    )

    # Corrupt v2.1.1 GRCh38 while keeping v4.1 valid: verifying 2.1.1 must fail, 4.1 still passes.
    v211_hg38.write_bytes(v211_hg38.read_bytes()[:-28])
    assert (
        _status(
            ref=library,
            verify_resource="gnomad",
            resource_build="hg38",
            resource_release="4.1",
        )["status"]
        == "verified"
    )
    with pytest.raises(api.CommandFailed, match="truncated"):
        _status(
            ref=library,
            verify_resource="gnomad",
            resource_build="hg38",
            resource_release="2.1.1",
        )

    # v4.1 is GRCh38-only.
    with pytest.raises(api.CommandFailed, match="GRCh38"):
        _status(
            ref=library,
            verify_resource="gnomad",
            resource_build="hg19",
            resource_release="4.1",
        )


def test_2247_inventory_reports_gnomad_state_per_release(tmp_path: Path) -> None:
    library = tmp_path / "reference"
    downloads = library / "downloads"
    downloads.mkdir(parents=True)
    vcf = downloads / "gnomad_hg38.vcf.bgz"
    vcf.write_bytes(b"v2.1.1")
    Path(f"{vcf}.tbi").write_bytes(b"index")
    datasets = tmp_path / "datasets"

    status = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert status["gnomadReleases"] == {
        "2.1.1": {
            "hg19": {"file": "", "installed": False},
            "hg38": {"file": str(vcf), "installed": True},
        },
        "4.1": {"hg38": {"file": "", "installed": False}},
    }

    table = downloads / "gnomad_hg38.tsv.gz"
    table.write_bytes(b"v4.1")
    status = _status(ref=library, mygenomes_library=datasets, inventory_only=True)
    assert status["gnomadReleases"]["2.1.1"]["hg38"]["installed"] is True
    assert status["gnomadReleases"]["4.1"]["hg38"] == {
        "file": str(table),
        "installed": False,
    }
