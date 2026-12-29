"""Reference bootstrap v1 inputs: Ensembl/T2T chains, native-build templates and
all-sites targets (#2609)."""

import gzip
import hashlib
import io
import json
import tarfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import bootstrap_chains, build_all_sites, build_reference_bootstrap
from scripts.build_23andme_b36_template import build36_rows

ENSEMBL = """\
chain 100 1 1000 + 10 20 1 1000 + 10 20 7
10

chain 100 chr1 1000 + 10 20 chr1 1000 + 10 20 8
10

chain 90 MT 16569 + 0 5 MT 16569 + 0 5 9
5

chain 80 HG1007_PATCH 500 + 0 5 2 900 + 0 5 10
5

chain 70 X 900 + 0 5 X 900 + 0 3 11
3 0 2
0
"""


def test_2609_ensembl_chains_ship_primary_chromosomes_with_chr_names_once() -> None:
    text = bootstrap_chains.normalize_ensembl_chain(ENSEMBL)
    headers = [line for line in text.splitlines() if line.startswith("chain")]
    assert headers == [
        "chain 100 chr1 1000 + 10 20 chr1 1000 + 10 20 1",
        "chain 90 chrM 16569 + 0 5 chrM 16569 + 0 5 2",
        "chain 70 chrX 900 + 0 5 chrX 900 + 0 3 3",
    ]
    assert "3 0 2\n0\n" in text
    assert "PATCH" not in text


def test_2609_shipped_chains_are_reproducible_and_t2t_unchanged(tmp_path: Path) -> None:
    ensembl = next(c for c in bootstrap_chains.CHAINS if c.ensembl)
    t2t = next(c for c in bootstrap_chains.CHAINS if not c.ensembl)
    upstream = tmp_path / "up.chain.gz"
    upstream.write_bytes(gzip.compress(ENSEMBL.encode()))
    first = bootstrap_chains.shipped_chain(ensembl, upstream)
    assert first == bootstrap_chains.shipped_chain(ensembl, upstream)
    assert gzip.decompress(first).startswith(b"chain 100 chr1 ")
    raw = tmp_path / "t2t.chain"
    raw.write_bytes(b"chain 1 chr1 10 + 0 1 chr1 10 + 0 1 1\n1\n")
    t2t_shipped = bootstrap_chains.shipped_chain(t2t, raw)
    assert t2t_shipped == bootstrap_chains.shipped_chain(t2t, raw)
    assert gzip.decompress(t2t_shipped) == raw.read_bytes()


def test_2609_no_ucsc_chain_is_shipped() -> None:
    assert len(bootstrap_chains.CHAINS) == 10
    assert all("ucsc" not in c.url for c in bootstrap_chains.CHAINS)
    assert "UCSC" not in bootstrap_chains.readme_section()


def test_2609_every_template_build_reaches_every_all_sites_build() -> None:
    for source in ("NCBI36", "GRCh37", "GRCh38"):
        for target in build_all_sites.BUILDS:
            assert source == target or (source, target) in build_all_sites.ROUTES
    shipped = {c.shipped_as for c in bootstrap_chains.CHAINS}
    assert {n for names in build_all_sites.ROUTES.values() for n in names} <= shipped


def test_2609_bootstrap_templates_are_on_native_builds() -> None:
    assert build_all_sites.native_build("23andMe_V2") == "NCBI36"
    assert build_all_sites.native_build("FTDNA_V1_Affy") == "NCBI36"
    assert build_all_sites.native_build("SelfDecode_V1") == "GRCh38"
    assert build_all_sites.native_build("FTDNA_V4Y") == "GRCh38"
    assert build_all_sites.native_build("23andMe_V5") == "GRCh37"


def _templates(
    *items: tuple[str, str, list[tuple[str, tuple[str, int]]]],
) -> Iterator[tuple[str, str, Iterator[tuple[str, tuple[str, int]]]]]:
    return iter([(name, build, iter(rows)) for name, build, rows in items])


def test_2609_all_sites_keep_native_lift_others_and_keep_rcrs_mito() -> None:
    lifts = {"NCBI36": lambda c, p: None if p == 99 else (c, p + 1000)}
    markers, lost = build_all_sites.all_sites(
        _templates(
            ("TellMeGen_V1", "GRCh37", [(".", ("chr2", 7))]),
            ("23andMe_V5", "GRCh37", [("rs1", ("chr1", 10)), ("i5", ("chrM", 73))]),
            (
                "23andMe_V2",
                "NCBI36",
                [("rs2", ("chr1", 20)), ("rs3", ("chr1", 99)), ("i6", ("chrM", 73))],
            ),
        ),
        "GRCh37",
        lifts,
    )
    assert markers == {
        ("chr2", 7): "chr2_7",
        ("chr1", 10): "rs1",
        ("chrM", 73): "i5",
        ("chr1", 1020): "rs2",
    }
    assert lost == Counter({"23andMe_V2": 1})


def test_2609_all_sites_targets_in_both_naming_styles() -> None:
    from wgsextract_cli.core.microarray.targets import _VERSION_LINE

    markers = {("chrM", 73): "i5", ("chr10", 5): "rs2", ("chr2", 9): "rs1"}
    chr_text = build_all_sites.tab_text(markers, prefixed=True)
    num_text = build_all_sites.tab_text(markers, prefixed=False)
    # The runtime's target format: its version line, then CHROM POS ID rows.
    assert chr_text.startswith(_VERSION_LINE + "#CHROM\tPOS\tID\n")
    body = [line for line in chr_text.splitlines() if not line.startswith("#")]
    assert body == ["chr2\t9\trs1", "chr10\t5\trs2", "chrM\t73\ti5"]
    assert "\nMT\t73\ti5\n" in num_text and "\n2\t9\trs1\n" in num_text
    assert build_all_sites.file_name("GRCh38", True) == "All_SNPs_GRCh38_chr.tab.gz"
    assert build_all_sites.file_name("CHM13v2", False) == "All_SNPs_CHM13v2_num.tab.gz"


class _Lifter:
    def __init__(self, table: dict[tuple[str, int], tuple[str, int]]) -> None:
        self.table = table

    def convert_coordinate(
        self, chrom: str, zero: int
    ) -> list[tuple[str, int, str, int]]:
        hit = self.table.get((chrom, zero + 1))
        return [(hit[0], hit[1] - 1, "+", 1)] if hit else []


def test_2609_23andme_v2_takes_reported_build36_positions_then_lifts() -> None:
    rows = [("rs1", "1", 500), ("rsY", "Y", 900), ("rsGone", "2", 7), ("i1", "MT", 3)]
    reported = {"rs1": ("1", 400), "i1": ("MT", 3), "rsNew": ("3", 50)}
    lifter = _Lifter({("chr1", 500): ("chr1", 400), ("chrY", 900): ("chrY", 800)})
    out, tally = build36_rows(rows, reported, lifter)
    assert out == [
        ("rs1", "1", 400),
        ("rsNew", "3", 50),
        ("rsY", "Y", 800),
        ("i1", "MT", 3),
    ]
    assert tally == Counter(reported=2, lift_agrees=1, lifted=1, dropped=1, added=1)


def _source(path: Path, members: dict[str, bytes]) -> str:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return hashlib.sha256(path.read_bytes()).hexdigest()


README_V040 = (
    "Intro\n\n"
    "Liftover Chain file (ucsc.edu, T2T):\n-- old\n* hg38ToHg19.over.chain.gz\n\n"
    "Y Chromosome SNPs file (yBrowse.org):\n"
    "-- Not included since reference bootstrap v0.2.0: gone\n\n"
    "Exome BED:\n-- exome.bed\n\n"
    "Microarray/:\n"
    "-- All Variants file to create CombinedKit from BAM; one for each build \n"
    "     and naming style\n"
    "-- Microarray RAW file templates\n"
).replace("\n", "\r\n")


def test_2609_v1_archive_drops_ucsc_chain_replaces_templates_and_has_manifest(
    tmp_path: Path,
) -> None:
    source = tmp_path / "v040.tar.gz"
    _source(
        source,
        {
            "reference/00README.txt": README_V040.encode(),
            "reference/hg38ToHg19.over.chain.gz": b"ucsc",
            "reference/hg38ToHg19.over.chain.gz.gzi": b"ucsc",
            "reference/hg19-chm13v2.chain": b"t2t",
            "reference/microarray/raw_file_templates/body/SelfDecode_V1.txt.gz": b"old",
        },
    )
    new_body = tmp_path / "SelfDecode_V1.txt.gz"
    new_body.write_bytes(b"grch38")
    sites = tmp_path / "All_SNPs_GRCh37_chr.tab.gz"
    sites.write_bytes(b"tab")
    t2t_gz = tmp_path / "hg19-chm13v2.chain.gz"
    t2t_gz.write_bytes(b"t2t-gz")
    additions = [
        ("reference/hg19-chm13v2.chain.gz", t2t_gz),
        ("reference/microarray/raw_file_templates/body/SelfDecode_V1.txt.gz", new_body),
        ("reference/microarray/all_sites/All_SNPs_GRCh37_chr.tab.gz", sites),
    ]
    v1 = SimpleNamespace(native_builds={"SelfDecode_V1": "GRCh38"})
    out = tmp_path / "out.tar.gz"
    removed, added = build_reference_bootstrap._copy(
        source,
        out,
        "1.0.0",
        additions,
        v1,  # type: ignore[arg-type]
    )
    assert removed == [
        "reference/hg38ToHg19.over.chain.gz",
        "reference/hg38ToHg19.over.chain.gz.gzi",
        "reference/hg19-chm13v2.chain",
    ]
    assert "reference/bootstrap_manifest.json" in added
    with tarfile.open(out) as tar:
        names = tar.getnames()

        def read(name: str) -> bytes:
            member = tar.extractfile(name)
            assert member is not None
            return member.read()

        body = read("reference/microarray/raw_file_templates/body/SelfDecode_V1.txt.gz")
        readme = read("reference/00README.txt").decode()
        manifest = json.loads(read("reference/bootstrap_manifest.json"))
    assert body == b"grch38"
    assert not any("hg38ToHg19" in n for n in names)
    assert "ucsc" not in readme.lower()
    assert (
        "Ensembl" in readme and "all_sites/: since reference bootstrap v1.0.0" in readme
    )
    assert "\n" not in readme.replace("\r\n", "")
    assert manifest["bootstrap_version"] == "1.0.0"
    assert manifest["template_builds"] == {"SelfDecode_V1": "GRCh38"}
    assert "reference/hg19-chm13v2.chain.gz" in manifest["files"]
    assert "reference/hg19-chm13v2.chain" not in manifest["files"]


def test_2609_v1_readme_without_a_chain_section_is_refused() -> None:
    with pytest.raises(SystemExit, match="no liftover chain section"):
        build_reference_bootstrap._update_readme(
            b"Y Chromosome SNPs file (yBrowse.org):\r\n-- Not included since "
            b"reference bootstrap v0.2.0\r\n\r\nExome BED\r\n",
            "1.0.0",
            has_templates=False,
            v1=True,
        )


def test_2609_microarray_requires_bootstrap_major_v1(tmp_path: Path) -> None:
    from wgsextract_cli.core.constants import BOOTSTRAP_MAJOR, BOOTSTRAP_VERSION
    from wgsextract_cli.core.ref_library.processing import require_bootstrap_major
    from wgsextract_cli.core.utils import UsageError

    assert BOOTSTRAP_MAJOR == 1
    with pytest.raises(UsageError, match="has no reference bootstrap"):
        require_bootstrap_major(str(tmp_path), "Microarray generation")
    (tmp_path / ".bootstrap-0.4.0").write_text("ok\n", encoding="utf-8")
    with pytest.raises(UsageError, match=r"needs reference bootstrap v1.*0\.4\.0"):
        require_bootstrap_major(str(tmp_path), "Microarray generation")
    (tmp_path / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    require_bootstrap_major(str(tmp_path), "Microarray generation")


def test_2609_all_sites_target_follows_build_and_naming(tmp_path: Path) -> None:
    import pytest

    from wgsextract_cli.core.constants import BOOTSTRAP_VERSION
    from wgsextract_cli.core.microarray.all_sites import all_sites_target
    from wgsextract_cli.core.utils import UsageError

    (tmp_path / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    folder = tmp_path / "microarray" / "all_sites"
    folder.mkdir(parents=True)
    for name in ("All_SNPs_GRCh37_num.tab.gz", "All_SNPs_CHM13v2_chr.tab.gz"):
        (folder / name).write_bytes(b"")
    fasta = tmp_path / "hs37d5.fa"
    Path(f"{fasta}.fai").write_text("1\t249250621\t3\t60\t61\n", encoding="utf-8")

    assert all_sites_target(str(tmp_path), "GRCh37", str(fasta)) == str(
        folder / "All_SNPs_GRCh37_num.tab.gz"
    )
    assert all_sites_target(str(tmp_path), "T2T-CHM13v2.0", None).endswith(
        "All_SNPs_CHM13v2_chr.tab.gz"
    )
    with pytest.raises(
        UsageError, match="All_SNPs_GRCh38_chr.tab.gz.*data get bootstrap"
    ):
        all_sites_target(str(tmp_path), "hg38", None)
    with pytest.raises(UsageError, match="Realign"):
        all_sites_target(str(tmp_path), "NCBI36", None)


def test_2609_v1_targets_come_from_the_archived_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review: --v1 --templates DIR built targets from the packaged templates
    while archiving DIR's; --v1 --no-templates kept stale bodies."""
    source = tmp_path / "v040.tar.gz"
    _source(source, {"reference/00README.txt": README_V040.encode()})
    digest = build_reference_bootstrap.sha256(source)
    with pytest.raises(SystemExit, match="--v1 needs templates"):
        build_reference_bootstrap.build(
            source, tmp_path / "a", "1.0.0", digest, None, tmp_path / "cache"
        )

    roots: list[list[Path]] = []

    class Stop(Exception):
        pass

    def built(given: list[Path], *_args: object) -> list[Path]:
        roots.append(given)
        raise Stop

    monkeypatch.setattr(build_reference_bootstrap.bootstrap_chains, "CHAINS", ())
    monkeypatch.setattr(build_reference_bootstrap.build_all_sites, "build", built)
    chosen = tmp_path / "chosen"
    (chosen / "body").mkdir(parents=True)
    (chosen / "body" / "Chip_V1.txt.gz").write_bytes(b"body")
    with pytest.raises(Stop):
        build_reference_bootstrap.build(
            source, tmp_path / "b", "1.0.0", digest, chosen, tmp_path / "cache"
        )
    assert roots[0][0] == chosen


@pytest.mark.parametrize("manifest_format", ["mapping", "list"])
def test_2609_ref_bootstrap_repairs_a_missing_target_or_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest_format: str
) -> None:
    """Review: with the v1 marker present, `data get bootstrap` returned early, so
    the fix it recommends for a missing target or chain repaired nothing."""
    import io

    from wgsextract_cli.core.constants import BOOTSTRAP_VERSION
    from wgsextract_cli.core.liftover_chains import CHAINS
    from wgsextract_cli.core.microarray.all_sites import all_sites_name
    from wgsextract_cli.core.ref_library import processing

    library = tmp_path / "reference"
    targets = library / "microarray" / "all_sites"
    targets.mkdir(parents=True)
    (library / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    shipped = [chain.name for chain in CHAINS.values()]
    tags = ("GRCh37", "GRCh38", "CHM13v2")
    sites = [all_sites_name(tag, prefixed) for tag in tags for prefixed in (1, 0)]
    for name in shipped:
        (library / name).write_bytes(b"installed")
    for name in sites:
        (targets / name).write_bytes(b"installed")
    listed = [f"reference/{n}" for n in shipped] + [
        f"reference/microarray/all_sites/{n}" for n in sites
    ]
    (library / "bootstrap_manifest.json").write_text(
        json.dumps(
            {
                "files": dict.fromkeys([*listed, "reference/00README.txt"], "0")
                if manifest_format == "mapping"
                else [*listed, "reference/00README.txt"]
            }
        ),
        encoding="utf-8",
    )
    assert processing.missing_shipped_resources(str(library)) == []
    downloads: list[str] = []

    def download(_url: str, dest: str, *_args: object, **_pin: object) -> bool:
        downloads.append(dest)
        with tarfile.open(dest, "w:gz") as tar:
            for name in (
                f"reference/{shipped[0]}",
                f"reference/microarray/all_sites/{sites[0]}",
            ):
                info = tarfile.TarInfo(name)
                info.size = len(b"restored")
                tar.addfile(info, io.BytesIO(b"restored"))
        return True

    monkeypatch.setattr(processing, "download_file", download)
    monkeypatch.setattr(processing, "install_bootstrap_support_files", lambda _d: True)
    # Installed: nothing is downloaded.
    assert processing.download_bootstrap(str(library))
    assert downloads == []
    (library / shipped[0]).unlink()
    (targets / sites[0]).unlink()
    # Microarray targets are now an independently removable pack, so only
    # missing liftOver chains trigger a bootstrap repair.
    assert processing.missing_shipped_resources(str(library)) == [shipped[0]]
    assert processing.download_bootstrap(str(library))
    assert len(downloads) == 1
    assert (library / shipped[0]).read_bytes() == b"restored"
    assert (targets / sites[0]).read_bytes() == b"restored"
    # Files that were never missing are kept, not overwritten.
    assert (library / shipped[1]).read_bytes() == b"installed"


def test_2609_all_sites_reads_vendor_par_chromosomes_as_x() -> None:
    """Review: Ancestry's 25 and FTDNA's XY are X's PAR, not mitochondria
    and not dropped: 218 GRCh37 sites were missing from the v1.0.0 targets."""
    for vendor, name in (("25", "chrX"), ("XY", "chrX"), ("26", "chrM")):
        assert build_all_sites.chr_name(vendor) == name
    for vendor, name in (("23", "chrX"), ("24", "chrY"), ("MT", "chrM")):
        assert build_all_sites.chr_name(vendor) == name
    assert build_all_sites.chr_name("0") is None


def test_2609_bootstrap_repair_refuses_an_online_only_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review: the repair check read bootstrap_manifest.json unguarded, so an
    online-only manifest would be recalled from the cloud without approval."""
    from tests.online_only_helpers import _forbid_reads, _offline
    from wgsextract_cli.core import execution_context
    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.core.ref_library import processing

    library = tmp_path / "reference"
    library.mkdir()
    manifest = library / "bootstrap_manifest.json"
    manifest.write_text(json.dumps({"files": {}}), encoding="utf-8")
    _offline(monkeypatch, manifest)
    attempts = _forbid_reads(monkeypatch, {manifest})
    with (
        execution_context.bound(cli_run=True),
        pytest.raises(OnlineOnlyError, match="--allow-online-only"),
    ):
        processing.missing_shipped_resources(str(library))
    assert attempts == []


def test_2609_chm13_all_sites_place_chrM_on_chm13s_own_chrM() -> None:
    """Review: the CHM13 targets kept rCRS chrM positions, though CHM13's chrM
    has another origin; they take the CHM13 site map's bridge instead."""
    from tests.microarray_template_cache import chm13_site_map_cache_dir

    # 3 and 26 are site-map sites; 5000 isn't, so it takes the pinned
    # alignment; 3100 is beside rCRS's 3107 placeholder indel, so it's left out.
    rcrs = [
        ("rsM3", ("chrM", 3)),
        ("rsM26", ("chrM", 26)),
        ("rsM5000", ("chrM", 5000)),
        ("rsM3100", ("chrM", 3100)),
    ]
    markers, lost = build_all_sites.all_sites(
        iter([("t", "GRCh37", iter(rcrs))]),
        "CHM13v2",
        {"GRCh37": lambda _chrom, _pos: None},
        build_all_sites.chm13_mito(cache_dir=chm13_site_map_cache_dir()),
    )
    assert markers == {
        ("chrM", 15995): "rsM3",
        ("chrM", 16018): "rsM26",
        ("chrM", 4423): "rsM5000",
    }
    assert lost == Counter({"t": 1})


def test_2696_legacy_uncompressed_t2t_chains_remain_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline bootstrap v1.0.0-v1.0.2 libraries with uncompressed T2T chains
    must remain usable for liftover and pass bootstrap verification."""
    import hashlib

    from wgsextract_cli.commands.ref.managed_resources import _verify_bootstrap
    from wgsextract_cli.core import liftover_chains
    from wgsextract_cli.core.microarray.targets import installed_chain_copy

    lib = tmp_path / "reference"
    lib.mkdir()
    (lib / "microarray" / "raw_file_templates" / "head").mkdir(parents=True)
    (
        lib / "microarray" / "raw_file_templates" / "head" / "MyHeritage_V2.csv"
    ).write_text("RSID\n", encoding="utf-8")
    (lib / "xgen_plus_spikein.GRCh38num.bed").write_text("1\t0\t1\n", encoding="utf-8")
    (lib / "ploidy_hg19.txt").write_text("X 1 100 M 1\n", encoding="utf-8")
    (lib / "ploidy_hg38.txt").write_text("X 1 100 M 1\n", encoding="utf-8")

    # Populate Ensembl .chain.gz and legacy uncompressed T2T .chain files with patched hashes.
    patched_chains: dict[tuple[str, str], liftover_chains.ChainSource] = {}
    for pair, chain in liftover_chains.CHAINS.items():
        if chain.legacy_name:
            payload = f"legacy-{chain.legacy_name}\n".encode()
            (lib / chain.legacy_name).write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            patched_chains[pair] = liftover_chains.ChainSource(
                chain.name,
                (),
                chain.sha256,
                size=chain.size,
                legacy_name=chain.legacy_name,
                legacy_sha256=digest,
            )
        else:
            payload = f"ensembl-{chain.name}\n".encode()
            (lib / chain.name).write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            patched_chains[pair] = liftover_chains.ChainSource(
                chain.name, (), digest, size=chain.size
            )

    monkeypatch.setattr(liftover_chains, "CHAINS", patched_chains)
    found = installed_chain_copy(patched_chains[("hg19", "t2t")], [lib])
    assert found == lib / "hg19-chm13v2.chain"
    _verify_bootstrap(str(lib))


def test_2696_normalize_retains_legacy_t2t_chain_unless_gz_matches_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only remove legacy .chain files when the .chain.gz matches its pinned SHA-256."""
    from wgsextract_cli.core import liftover_chains
    from wgsextract_cli.core.ref_library import bootstrap_scope

    lib = tmp_path / "reference"
    lib.mkdir()
    valid_gz = b"valid-compressed-chain-bytes"
    valid_sha = hashlib.sha256(valid_gz).hexdigest()
    patched = {
        ("hg19", "t2t"): liftover_chains.ChainSource(
            "hg19-chm13v2.chain.gz",
            (),
            valid_sha,
            size=len(valid_gz),
            legacy_name="hg19-chm13v2.chain",
            legacy_sha256="0" * 64,
        )
    }
    monkeypatch.setattr(bootstrap_scope, "CHAINS", patched)

    legacy = lib / "hg19-chm13v2.chain"
    replacement = lib / "hg19-chm13v2.chain.gz"
    legacy.write_bytes(b"valid-legacy-chain")
    replacement.write_bytes(b"")  # empty/truncated replacement

    bootstrap_scope.normalize_bootstrap_layout(str(lib))
    assert legacy.is_file()

    replacement.write_bytes(valid_gz)
    bootstrap_scope.normalize_bootstrap_layout(str(lib))
    assert not legacy.exists()
    assert replacement.is_file()
