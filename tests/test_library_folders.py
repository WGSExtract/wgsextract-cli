"""reference_genome_library holds only reference genomes; mygenomes_library
holds the user's genomes, and its older names (dataset_library,
genome_library) still name it."""

from pathlib import Path

from wgsextract_cli.core import config
from wgsextract_cli.core.config import mygenomes_library, settings
from wgsextract_cli.core.ref_library.assets import (
    library_of_genomes_dir,
    reference_genomes_dir,
    reference_library_of,
)
from wgsextract_cli.core.ref_library.resolver import library_roots


def test_without_the_setting_a_workspace_keeps_genomes_beside_reference(tmp_path):
    settings.pop("reference_genome_library", None)
    reference = tmp_path / "reference"
    reference.mkdir()
    # Beside the reference data, not inside it, so each is sized and moved on its own.
    assert reference_genomes_dir(reference) == str(tmp_path / "genomes")
    assert library_of_genomes_dir(tmp_path / "genomes") == str(reference)
    # An empty genomes/ left inside (as older setups made) does not pull them back in.
    (reference / "genomes").mkdir()
    assert reference_genomes_dir(reference) == str(tmp_path / "genomes")


def test_a_reference_library_with_genomes_inside_keeps_them_there(tmp_path):
    settings.pop("reference_genome_library", None)
    reference = tmp_path / "reference"
    nested = reference / "genomes"
    nested.mkdir(parents=True)
    (nested / "hs38.fa.gz").write_bytes(b"")
    # The WGSE v4 layout: genomes already installed there stay where they are.
    assert reference_genomes_dir(reference) == str(nested)
    assert library_of_genomes_dir(nested) == str(reference)


def test_any_other_library_keeps_genomes_inside_it(tmp_path):
    settings.pop("reference_genome_library", None)
    # Two such libraries side by side must not share one genomes folder.
    assert reference_genomes_dir(tmp_path / "lib") == str(tmp_path / "lib" / "genomes")
    assert library_of_genomes_dir(tmp_path / "lib" / "genomes") == str(tmp_path / "lib")


def test_the_configured_library_keeps_its_genomes_in_their_own_folder(tmp_path):
    lib, genomes = tmp_path / "reference", tmp_path / "genomes"
    lib.mkdir()
    genomes.mkdir()
    fasta = genomes / "hg38.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    settings["reference_library"] = str(lib)
    settings["reference_genome_library"] = str(genomes)

    assert reference_genomes_dir(lib) == str(genomes)
    assert library_of_genomes_dir(genomes) == str(lib)
    assert reference_library_of(fasta) == str(lib)
    roots = library_roots(str(fasta))
    assert roots == (str(lib), str(fasta), None)
    # Another library named explicitly keeps its own genomes folder.
    other = tmp_path / "other"
    assert reference_genomes_dir(other) == str(other / "genomes")


def test_mygenomes_library_reads_its_older_names(tmp_path):
    settings.pop("mygenomes_library", None)
    settings["genome_library"] = str(tmp_path / "people")
    assert mygenomes_library() == str(tmp_path / "people")
    settings["dataset_library"] = str(tmp_path / "datasets")
    assert mygenomes_library() == str(tmp_path / "datasets")
    settings["mygenomes_library"] = str(tmp_path / "mygenomes")
    assert mygenomes_library() == str(tmp_path / "mygenomes")


def test_config_file_older_names_load_as_mygenomes_library(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        f'genome_library = "{Path(tmp_path, "people").as_posix()}"\n', encoding="utf-8"
    )
    monkeypatch.setattr(config, "get_config_path", lambda: path)
    loaded = config.load_config()
    assert Path(loaded["mygenomes_library"]) == tmp_path / "people"


def test_2787_library_racy_mtime_covers_coarse_whole_second_timestamps():
    from wgsextract_cli.server.library import _is_racy_mtime

    scan_ns = 1_700_000_005_500_000_000
    # Whole-second coarse mtime within 2 seconds of scan start is racy.
    assert _is_racy_mtime(scan_ns, 1_700_000_004_000_000_000) is True
    # Whole-second coarse mtime >= 2 seconds older is safe.
    assert _is_racy_mtime(scan_ns, 1_700_000_003_000_000_000) is False
    # Sub-second fine mtime 200 ms old is safe, 1 ms old is racy.
    assert _is_racy_mtime(scan_ns, scan_ns - 200_000_000) is False
    assert _is_racy_mtime(scan_ns, scan_ns - 1_000_000) is True
    # Equal or future mtime is always racy.
    assert _is_racy_mtime(scan_ns, scan_ns) is True
    assert _is_racy_mtime(scan_ns, scan_ns + 500_000_000) is True
