"""The Library page's Install buttons turn into Delete once an item is
installed: each installer has a delete, and `ref status` reports the item
gone afterwards."""

import json
from functools import partial
from pathlib import Path

import pytest

from tests.bootstrap_fixtures import (
    fake_bootstrap_downloads as fake_bootstrap_downloads,
)
from tests.cli_helpers import run_wgsextract
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.ref.library_status import ref_status_values
from wgsextract_cli.core import ancestry_reference
from wgsextract_cli.core.cytobands import cytoband_path
from wgsextract_cli.core.gene_map import are_gene_maps_installed
from wgsextract_cli.core.ref_library.removal import remove_genome
from wgsextract_cli.core.utils import UsageError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

AADR = Path("aadr", "v66.p1_2M.aadr.patch.PUB.snp.gz")
AADR_HO = Path("aadr", "v66.p1.tsv.gz")


@pytest.fixture(autouse=True)
def _fast_cli_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests._vcf_cli_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)


def _values(reflib: Path) -> dict[str, str]:
    status = api.ref.status(api.RefStatusParams(ref=reflib)).details
    return ref_status_values(status)


def _touch(*paths: Path) -> None:
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")


def test_1901_pharmgkb_delete_clears_interrupted_download_without_table(tmp_path):
    folder = tmp_path / "downloads"
    partial = folder / "pharmgkb_hg38.tsv.gz.clinical.zip.partial"
    source = Path(f"{partial}.source")
    other = folder / "other.zip.partial"
    _touch(partial, source, other)

    api.data.remove(api.DataRemoveParams(dataset="pharmgkb", ref=tmp_path))

    assert not partial.exists()
    assert not source.exists()
    assert other.is_file()


@pytest.mark.parametrize(
    ("dataset", "filename"),
    [
        ("alphamissense", ".alphamissense_hg38.tsv.gz.source.download.json"),
        ("pharmgkb", "pharmgkb_hg38.tsv.gz.clinical.zip.download.json"),
    ],
)
def test_1901_delete_finds_orphan_source_records_without_installed_tables(
    tmp_path, dataset, filename
):
    source = tmp_path / "ref" / filename
    other = tmp_path / "ref" / ".other_hg38.tsv.gz.source.download.json"
    _touch(source, other)

    api.data.remove(api.DataRemoveParams(dataset=dataset, ref=tmp_path))

    assert not source.exists()
    assert other.is_file()


def test_1901_remove_genome_also_removes_its_first_use_source_records(tmp_path):
    fasta = tmp_path / "genomes/hs38.fa.gz"
    records = tmp_path / "manifests/downloads"
    own = records / "hs38.fa.gz/source/hs38.fa.gz.download.json"
    other = records / "another.fa.gz/source/another.fa.gz.download.json"
    _touch(fasta, own, other)

    remove_genome(fasta.parent, fasta.name)

    assert not fasta.exists()
    assert not own.exists()
    assert other.is_file()


def test_1901_genome_delete_clears_an_adjacent_ref_download_manifest(tmp_path):
    fasta = tmp_path / "genomes/hs38.fa.gz"
    fasta.parent.mkdir()
    with serving(None, {"first": b"old", "second": b"replacement"}) as server:
        api.ref.get(api.RefGetParams(url=server.url_for("first"), out=fasta))
        remove_genome(fasta.parent, fasta.name)
        api.ref.get(api.RefGetParams(url=server.url_for("second"), out=fasta))

    assert fasta.read_bytes() == b"replacement"


def test_1901_orphan_manifest_does_not_authorize_deleting_a_directory(tmp_path):
    directory = tmp_path / "downloads/alphamissense_hg38.tsv.gz"
    manifest = directory.with_suffix(".gz.download.json")
    keep = directory / "keep"
    _touch(keep, manifest)

    api.data.remove(api.DataRemoveParams(dataset="alphamissense", ref=tmp_path))

    assert keep.is_file()
    assert not manifest.exists()


def test_1901_remove_genome_does_not_follow_linked_source_manifest_parent(tmp_path):
    library, outside = tmp_path / "library", tmp_path / "outside"
    record = outside / "downloads/hs38.fa.gz/source/hs38.fa.gz.download.json"
    fasta = library / "genomes/hs38.fa.gz"
    _touch(fasta, record)
    (library / "manifests").symlink_to(outside, target_is_directory=True)

    remove_genome(fasta.parent, fasta.name)

    assert not fasta.exists()
    assert record.is_file()


@pytest.mark.parametrize(
    ("command", "files", "value"),
    [
        (
            "spliceai",
            ["downloads/spliceai_hg38.vcf.gz", "downloads/spliceai_hg38.vcf.gz.tbi"],
            "library.spliceaiInstalled",
        ),
        (
            "alphamissense",
            [
                "downloads/alphamissense_hg19.tsv.gz",
                "downloads/alphamissense_hg19.tsv.gz.tbi",
            ],
            "library.alphamissenseInstalled",
        ),
        (
            "pharmgkb",
            ["downloads/pharmgkb_hg38.vcf.gz", "downloads/pharmgkb_hg38.vcf.gz.csi"],
            "library.pharmgkbInstalled",
        ),
    ],
)
def test_annotation_resource_delete_removes_files_and_indexes(
    tmp_path, command, files, value
):
    reflib = tmp_path / "reference"
    _touch(*(reflib / f for f in files), reflib / "downloads" / "clinvar_hg38.vcf.gz")
    assert _values(reflib)[value] == "true"

    run_wgsextract("data", "remove", command, "--ref", str(reflib))

    assert not any((reflib / f).exists() for f in files)
    assert (reflib / "downloads" / "clinvar_hg38.vcf.gz").is_file()  # not theirs
    assert _values(reflib)[value] == "false"


def test_bootstrap_skips_aadr_and_its_install_and_delete_toggle(
    tmp_path, monkeypatch, fake_bootstrap_downloads
):
    reflib = tmp_path / "reference"

    def bootstrap(path: str, *, cancel_event=None) -> bool:
        # The archive's download is tested elsewhere.
        _touch(Path(path, ".bootstrap-0.2.0"))
        return True

    monkeypatch.setattr(
        "wgsextract_cli.core.reference_processing.download_bootstrap", bootstrap
    )
    api.data.get(api.DataGetParams(dataset="bootstrap", ref=reflib))
    # Bootstrap pre-installs AADR companion panels while keeping them removable.
    assert (reflib / AADR).read_bytes() == fake_bootstrap_downloads
    assert (reflib / AADR_HO).is_file()
    assert are_gene_maps_installed(str(reflib))
    assert all(cytoband_path(reflib, build).is_file() for build in ("hg19", "hg38"))
    assert ancestry_reference.installed(str(reflib))
    assert ancestry_reference.regions_installed(str(reflib))
    assert ancestry_reference.painting_installed(str(reflib))
    assert not list(reflib.glob("*.chain*"))
    values = _values(reflib)
    assert values["library.aadrInstalled"] == "true"
    assert values["library.isBootstrapped"] == "true"

    run_wgsextract("data", "remove", "aadr", "--ref", str(reflib))
    assert not (reflib / "aadr").exists()
    values = _values(reflib)
    assert values["library.aadrInstalled"] == "false"
    assert values["library.isBootstrapped"] == "true"

    run_wgsextract("data", "get", "aadr", "--ref", str(reflib))
    assert (reflib / AADR).read_bytes() == fake_bootstrap_downloads
    assert (reflib / AADR_HO).is_file()
    assert _values(reflib)["library.aadrInstalled"] == "true"


@pytest.mark.parametrize("verb", ["get", "remove"])
def test_data_verbs_reject_unknown_dataset(tmp_path, verb):
    with pytest.raises((UsageError, SystemExit)):
        run_wgsextract("data", verb, "not-a-dataset", "--ref", str(tmp_path))


def test_ybrowse_delete_removes_every_snapshot(tmp_path):
    reflib = tmp_path / "reference"
    root = reflib / "ybrowse" / "hg38"
    version = "a" * 64
    _touch(root / version / "manifest.json", root / ("b" * 64) / "manifest.json")
    (root / "current.json").write_text(
        json.dumps({"version": version}), encoding="utf-8"
    )
    assert _values(reflib)["library.ybrowseInstalled"] == "true"

    run_wgsextract("data", "remove", "ybrowse", "--ref", str(reflib))

    assert not (reflib / "ybrowse").exists()
    assert _values(reflib)["library.ybrowseInstalled"] == "false"


@pytest.mark.parametrize("dataset", ["microarray-targets", "aadr"])
def test_aadr_removal_refuses_busy_install_without_deleting_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dataset: str
) -> None:
    from wgsextract_cli.core import file_lock
    from wgsextract_cli.core.aadr_resources import aadr_install_lock_path

    # Hold the installer's guard between publishing the two panels. Make a
    # contending remover try the real lock once rather than wait for a timeout.
    lock = aadr_install_lock_path(str(tmp_path))
    params = api.DataRemoveParams(dataset=dataset, ref=tmp_path)
    target = tmp_path / "microarray" / "All_SNPs_hg38_ref.tab.gz"
    _touch(target)
    with file_lock.exclusive_lock(lock):
        _touch(tmp_path / AADR_HO)
        monkeypatch.setattr(
            file_lock, "exclusive_lock", partial(file_lock.exclusive_lock, timeout=0)
        )
        with pytest.raises(api.CommandFailed) as failure:
            api.data.remove(params)
        assert target.is_file()
        assert (tmp_path / AADR_HO).is_file()
        assert "AADR installation" in str(failure.value)
        assert "try again" in str(failure.value).lower()
        _touch(tmp_path / AADR)

    api.data.remove(params)
    assert not (tmp_path / "aadr").exists()
    assert target.is_file() == (dataset == "aadr")


def test_microarray_targets_delete_removes_them_and_their_leftovers(tmp_path):
    reflib = tmp_path / "reference"
    target = reflib / "microarray" / "All_SNPs_hg38_ref.tab.gz"
    legacy = reflib / "downloads" / "All_SNPs_hg19_ref.tab.gz"
    kept = reflib / "microarray" / "raw_file_templates" / "head" / "23andMe_V5.csv"
    _touch(
        target,
        Path(f"{target}.tbi"),
        Path(f"{target}.lock.guard"),
        reflib / "microarray" / "All_SNPs_hg38_ref.tab.manifest.json",
        legacy,
        kept,
    )
    assert _values(reflib)["library.annotationVcfInstalled"] == "true"

    run_wgsextract("data", "remove", "microarray-targets", "--ref", str(reflib))

    assert not (reflib / "microarray").exists()
    assert not legacy.exists() and not kept.exists()
    assert _values(reflib)["library.annotationVcfInstalled"] == "false"


def test_vep_delete_removes_one_release_only(tmp_path):
    reflib = tmp_path / "reference"
    species = reflib / "vep" / "homo_sapiens"
    _touch(
        species / "116_GRCh38" / "info.txt",
        species / "115_GRCh37" / "info.txt",
        reflib / "vep" / "homo_sapiens_vep_116_GRCh38.tar.gz.partial",
    )
    params = api.DataRemoveParams(dataset="vep", ref=reflib, engine="ensembl")

    api.data.remove(params)

    assert sorted(p.name for p in species.iterdir()) == ["115_GRCh37"]
    assert not (reflib / "vep" / "homo_sapiens_vep_116_GRCh38.tar.gz.partial").exists()
    assert _values(reflib)["library.vepCacheInstalled"] == "true"  # 115 is left

    api.data.remove(
        api.DataRemoveParams(
            dataset="vep",
            ref=reflib,
            vep_version="115",
            assembly="GRCh37",
            engine="ensembl",
        )
    )
    assert not species.exists()
    assert (reflib / "vep").is_dir()  # the cache folder itself stays
    assert _values(reflib)["library.vepCacheInstalled"] == "false"


def test_deleting_what_is_not_installed_succeeds(tmp_path):
    reflib = tmp_path / "reference"
    reflib.mkdir()
    for command in ("spliceai", "pharmgkb", "microarray-targets"):
        run_wgsextract("data", "remove", command, "--ref", str(reflib))
    run_wgsextract("data", "remove", "aadr", "--ref", str(reflib))
    assert (
        api.data.remove(api.DataRemoveParams(dataset="vep", ref=reflib)).status == "ok"
    )
    assert sorted(reflib.iterdir()) == []


def test_2194_extended_annotation_deletes_scope_to_resource_and_build(tmp_path):
    reflib = tmp_path / "reference"
    downloads = reflib / "downloads"
    _touch(
        downloads / "clinvar_hg38.vcf.gz",
        downloads / "clinvar_hg38.vcf.gz.tbi",
        downloads / "revel_hg19.tsv.gz",
        downloads / "revel_hg19.tsv.gz.tbi",
        downloads / "gnomad_hg38.tsv.gz",
        downloads / "gnomad_hg38.tsv.gz.tbi",
        downloads / ".gnomad_hg38_parts_v4" / "chr1.tsv.gz",
        downloads / "cadd_hg38.tsv.gz",
        downloads / "cadd_hg38.tsv.gz.tbi",
        downloads / "cadd_indel_hg38.tsv.gz",
        downloads / "cadd_indel_hg38.tsv.gz.tbi",
        downloads / "cadd_hg19.tsv.gz",
        downloads / "cadd_hg19.tsv.gz.tbi",
        downloads / "gerp_hg38.bw",
        downloads / "gerp_hg19.bw",
        downloads / "phylop_hg38.bw",
        downloads / "phylop_hg19.bw",
    )

    api.data.remove(api.DataRemoveParams(dataset="clinvar", ref=reflib))
    assert not (downloads / "clinvar_hg38.vcf.gz").exists()

    api.data.remove(api.DataRemoveParams(dataset="revel", ref=reflib))
    assert not (downloads / "revel_hg19.tsv.gz").exists()

    api.data.remove(api.DataRemoveParams(dataset="gnomad", ref=reflib, release="4.1"))
    assert not (downloads / "gnomad_hg38.tsv.gz").exists()
    assert not (downloads / ".gnomad_hg38_parts_v4").exists()

    # Build-specific deletes leave the other build intact.
    api.data.remove(api.DataRemoveParams(dataset="cadd", ref=reflib, build="hg38"))
    assert not (downloads / "cadd_hg38.tsv.gz").exists()
    assert not (downloads / "cadd_indel_hg38.tsv.gz").exists()
    assert (downloads / "cadd_hg19.tsv.gz").is_file()

    api.data.remove(api.DataRemoveParams(dataset="gerp", ref=reflib, build="hg38"))
    assert not (downloads / "gerp_hg38.bw").exists()
    assert (downloads / "gerp_hg19.bw").is_file()

    api.data.remove(api.DataRemoveParams(dataset="phylop", ref=reflib, build="hg19"))
    assert not (downloads / "phylop_hg19.bw").exists()
    assert (downloads / "phylop_hg38.bw").is_file()


def test_2194_annotation_delete_removes_partial_only_downloads_and_preserves_build(
    tmp_path: Path,
) -> None:
    reflib = tmp_path / "reference"
    downloads = reflib / "downloads"
    hg38_partials = [
        downloads / "cadd_hg38.tsv.gz.partial",
        downloads / "cadd_hg38.tsv.gz.partial.segments",
        downloads / "cadd_hg38.tsv.gz.partial.source",
        downloads / "cadd_indel_hg38.tsv.gz.partial",
        downloads / "cadd_hg38.tsv.gz.tbi.partial",
    ]
    hg19_partials = [
        downloads / "cadd_hg19.tsv.gz.partial",
        downloads / "cadd_hg19.tsv.gz.partial.source",
    ]
    _touch(*hg38_partials, *hg19_partials)

    api.data.remove(api.DataRemoveParams(dataset="cadd", ref=reflib, build="hg38"))

    for path in hg38_partials:
        assert not path.exists(), path
    for path in hg19_partials:
        assert path.is_file(), path


@pytest.mark.parametrize("subdir", ["downloads", "ref"])
def test_2194_annotation_delete_never_follows_symlinked_dirs_outside_scope(
    tmp_path: Path, subdir: str
) -> None:
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.ref_library.removal import (
        annotation_resource_paths,
        gnomad_staging_dirs,
    )

    library = tmp_path / "library"
    outside = tmp_path / "outside"
    library.mkdir()
    outside_files = [
        outside / "clinvar_hg38.vcf.gz",
        outside / "clinvar_hg38.vcf.gz.tbi",
        outside / "cadd_hg38.tsv.gz.partial",
        outside / "gnomad_hg38.vcf.bgz",
        outside / "gnomad_hg38.tsv.gz",
        outside / "pharmgkb_hg38.tsv.gz",
        outside / "dbsnp_common_hg38.vcf.gz",
        outside / ".gnomad_hg38_parts_v4" / "chr1.tsv.gz",
    ]
    _touch(*outside_files)
    (library / subdir).symlink_to(outside, target_is_directory=True)

    with read_scope.limited_to_folders([library]):
        assert annotation_resource_paths(str(library), "clinvar") == []
        assert annotation_resource_paths(str(library), "cadd", build="hg38") == []
        assert gnomad_staging_dirs(str(library)) == []

        api.data.remove(api.DataRemoveParams(dataset="clinvar", ref=library))
        api.data.remove(api.DataRemoveParams(dataset="cadd", ref=library, build="hg38"))
        api.data.remove(
            api.DataRemoveParams(dataset="gnomad", ref=library, release="2.1.1")
        )
        api.data.remove(
            api.DataRemoveParams(dataset="gnomad", ref=library, release="4.1")
        )
        api.data.remove(api.DataRemoveParams(dataset="pharmgkb", ref=library))
        api.data.remove(api.DataRemoveParams(dataset="dbsnp", ref=library))

    for path in outside_files:
        assert path.is_file(), path


def test_2194_gnomad_delete_scopes_to_selected_release(tmp_path: Path) -> None:
    reflib = tmp_path / "reference"
    downloads = reflib / "downloads"
    v211_files = [
        downloads / "gnomad_hg38.vcf.bgz",
        downloads / "gnomad_hg38.vcf.bgz.tbi",
        downloads / "gnomad_hg19.vcf.bgz",
        downloads / "gnomad_hg19.vcf.bgz.tbi",
        downloads / "gnomad_hg19.vcf.bgz.partial",
        downloads / "gnomad_hg38.vcf.gz",
        downloads / "gnomad_hg38.vcf.gz.tbi",
        downloads / "gnomad_hg19.vcf.gz",
        downloads / "gnomad_hg19.vcf.gz.tbi",
        downloads / "gnomad_hg19.vcf.gz.partial",
        downloads / "gnomad_hg19.vcf.gz.download.json",
    ]
    v41_files = [
        downloads / "gnomad_hg38.tsv.gz",
        downloads / "gnomad_hg38.tsv.gz.tbi",
        downloads / "gnomad_hg38.tsv.gz.partial",
        downloads / "gnomad_hg38.tsv.gz.partial.tbi",
        downloads / ".gnomad_hg38_parts_v4" / "chr1.tsv.gz",
    ]
    _touch(*v211_files, *v41_files)

    # Deleting 4.1 removes the v4.1 table, partials and staging, keeping v2.1.1 intact.
    api.data.remove(api.DataRemoveParams(dataset="gnomad", ref=reflib, release="4.1"))
    for path in v41_files:
        assert not path.exists(), path
    assert not (downloads / ".gnomad_hg38_parts_v4").exists()
    for path in v211_files:
        assert path.is_file(), path

    # Re-create 4.1 and delete 2.1.1 (default): removes v2.1.1, keeping v4.1 intact.
    _touch(*v41_files)
    api.data.remove(api.DataRemoveParams(dataset="gnomad", ref=reflib, release="2.1.1"))
    for path in v211_files:
        assert not path.exists(), path
    for path in v41_files:
        assert path.is_file(), path


def test_3161_annotation_partial_before_index(tmp_path):
    from wgsextract_cli.core.ref_library.removal import annotation_resource_paths

    fragment = tmp_path / "downloads/clinvar_hg38.vcf.gz.partial.tbi"
    _touch(fragment)
    assert fragment in annotation_resource_paths(str(tmp_path), "clinvar")
