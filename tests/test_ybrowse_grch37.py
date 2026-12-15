"""GRCh37 targeted Y VCF lifted from the installed GRCh38 yBrowse sites (#1186)."""

import gzip
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.fake_sambamba import fake_sambamba
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.test_ybrowse import mini_snapshot
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.core import ybrowse, ybrowse_grch37
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.y_liftover import YLiftOver

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()


_A_CHUNK = b"A" * (1 << 20)
_GRCH37_Y_PREFIX = bytearray(b"A" * 5100)
_GRCH37_Y_PREFIX[120] = ord("T")
_GRCH37_Y_PREFIX[130] = ord("C")
_GRCH37_Y_PREFIX[149:160] = b"N" * 11
_GRCH37_Y_PREFIX[5049] = ord("T")
_GRCH37_Y_PREFIX_BYTES = bytes(_GRCH37_Y_PREFIX)

Y38 = ybrowse.Y_LENGTH
Y37 = ybrowse_grch37.Y_LENGTH
# A synthetic GRCh38 -> GRCh37 chain (0-based, half-open blocks): +100 for
# 0-1000; 1000-1100 reverse onto 5000-5100 (GRCh37 pos = 6101 - GRCh38 pos);
# 2000-2010 onto two places, one of which 2100-2110 lands on alone; 3000-3010 and 3100-3110 onto the same place, and
# 4000-4010 and 4100-4110 too.
CHAIN = "".join(
    f"chain {score} chrY {Y38} + {start} {end} Y {Y37} {strand} {q} {q + end - start} "
    f"{score}\n{end - start}\n\n"
    for score, start, end, strand, q in (
        (100, 0, 1000, "+", 100),
        (90, 1000, 1100, "-", Y37 - 5100),
        (80, 2000, 2010, "+", 7000),
        (70, 2000, 2010, "+", 7100),
        (65, 2100, 2110, "+", 7000),
        (60, 3000, 3010, "+", 8000),
        (50, 3100, 3110, "+", 8000),
        (40, 4000, 4010, "+", 9000),
        (30, 4100, 4110, "+", 9000),
    )
)
# Synthetic GRCh38 alleles: where each lands on GRCh37 and what happens to it.
ROWS = [
    "chrY\t11\tSYN_C\tA\tC\t.\t.\tHG=R-C;ISOGG=R1;AA=A\tGT\t0",  # 111, kept
    "chrY\t11\tSYN_ALIAS\tA\tC\t.\t.\tHG=R-C2;AA=A\tGT\t0",  # its alias
    "chrY\t21\tSYN_INV\tA\tT\t.\t.\tHG=R-INV;AA=A\tGT\t0",  # 121 is T: swapped
    "chrY\t31\tSYN_NEITHER\tA\tG\t.\t.\tHG=R-X\tGT\t0",  # 131 is C: dropped
    "chrY\t55\tSYN_PAR\tA\tG\t.\t.\tHG=R-X\tGT\t0",  # 155 is N: dropped
    "chrY\t1051\tSYN_REV\tA\tG\t.\t.\tHG=R-REV;AA=A\tGT\t0",  # 5050, complemented
    "chrY\t2005\tSYN_MULTI\tA\tG\t.\t.\tHG=R-X\tGT\t0",  # placed twice: dropped
    # Placed once, but where SYN_MULTI may land: dropped as ambiguous too.
    "chrY\t2105\tSYN_MULTI_PARTNER\tA\tG\t.\t.\tHG=R-X\tGT\t0",
    "chrY\t3005\tSYN_COL1\tA\tG\t.\t.\tHG=R-X\tGT\t0",  # both on 8005: dropped
    "chrY\t3105\tSYN_COL2\tA\tG\t.\t.\tHG=R-X\tGT\t0",
    # A collision drops both sites even when only one passes the allele check.
    "chrY\t4005\tSYN_COL3\tA\tG\t.\t.\tHG=R-X\tGT\t0",
    "chrY\t4105\tSYN_COL4\tC\tG\t.\t.\tHG=R-X\tGT\t0",
    "chrY\t9001\tSYN_UNLIFTED\tA\tG\t.\t.\tHG=R-X\tGT\t0",  # no block
]


def grch37_y(path: Path, name: str) -> Path:
    """An all-A GRCh37-length chrY: 121 T, 131 C, 150-160 N (a masked PAR), 5050 T."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = f">{name}\n".encode("ascii")
    remaining = Y37 - len(_GRCH37_Y_PREFIX_BYTES)
    full_chunks, tail = divmod(remaining, len(_A_CHUNK))
    with open(path, "wb") as stream:
        stream.write(header)
        stream.write(_GRCH37_Y_PREFIX_BYTES)
        for _ in range(full_chunks):
            stream.write(_A_CHUNK)
        if tail:
            stream.write(_A_CHUNK[:tail])
        stream.write(b"\n")
    Path(f"{path}.fai").write_text(
        f"{name}\t{Y37}\t{len(header)}\t{Y37}\t{Y37 + 1}\n", encoding="ascii"
    )
    return path


def _copy_tree(src_dir: Path, dst_dir: Path) -> None:
    for src in src_dir.rglob("*"):
        rel = src.relative_to(src_dir)
        if rel.name == "complete":
            continue
        dst = dst_dir / rel
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def _write_y_bam(bam_path: Path, name: str) -> str:
    if _pysam is not None:
        header = {"SQ": [{"SN": name, "LN": Y37}]}
        seq = "CAAAAAAAAATAAAAAAAAA"
        quals = _pysam.qualitystring_to_array("I" * 20)
        cigar = [(0, 20)]
        with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            for i in range(30):
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = f"r{i}"
                seg.flag = 16 if i % 2 else 0
                seg.reference_id = 0
                seg.reference_start = 110
                seg.mapping_quality = 60
                seg.cigartuples = cigar
                seg.query_sequence = seq
                seg.query_qualities = quals
                out.write(seg)
        _pysam.index(str(bam_path))
        return str(bam_path)
    lines = [f"@SQ\tSN:{name}\tLN:{Y37}"] + [
        f"r{i}\t{16 if i % 2 else 0}\t{name}\t111\t60\t20M\t*\t0\t0"
        "\tCAAAAAAAAATAAAAAAAAA\tIIIIIIIIIIIIIIIIIIII"
        for i in range(30)
    ]
    return sam_to_bam(lines, bam_path)


def _read_vcf_records_and_header(output: Path) -> tuple[list[str], str]:
    if _pysam is not None:
        with _pysam.VariantFile(str(output)) as vf:
            header = str(vf.header)
            records: list[str] = []
            for rec in vf:
                alts = ",".join(rec.alts) if rec.alts else "."
                hg = rec.info.get("HG")
                hg_str = (
                    ",".join(str(x) for x in hg)
                    if isinstance(hg, tuple)
                    else (str(hg) if hg is not None else ".")
                )
                isogg = rec.info.get("ISOGG")
                isogg_str = (
                    ",".join(str(x) for x in isogg)
                    if isinstance(isogg, tuple)
                    else (str(isogg) if isogg is not None else ".")
                )
                aa = rec.info.get("AA")
                aa_str = (
                    ",".join(str(x) for x in aa)
                    if isinstance(aa, tuple)
                    else (str(aa) if aa is not None else ".")
                )
                gts: list[str] = []
                for sample in rec.samples.values():
                    alleles = sample.get("GT")
                    if not alleles:
                        gts.append(".")
                    else:
                        sep = "|" if sample.phased else "/"
                        gts.append(
                            sep.join("." if a is None else str(a) for a in alleles)
                        )
                row = "\t".join(
                    [
                        str(rec.pos),
                        rec.id or ".",
                        rec.ref or ".",
                        alts,
                        hg_str,
                        isogg_str,
                        aa_str,
                        *gts,
                    ]
                )
                records.append(row)
        return records, header
    records = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%POS\t%ID\t%REF\t%ALT\t%INFO/HG\t%INFO/ISOGG\t%INFO/AA[\t%GT]\n",
            str(output),
        ],
        capture_output=True,
    ).stdout.splitlines()
    header = run_command(
        ["bcftools", "view", "-h", str(output)], capture_output=True
    ).stdout
    return records, header


@pytest.fixture(scope="module")
def _cached_grch37_libraries(
    tmp_path_factory: pytest.TempPathFactory,
) -> Any:
    cache_root = shared_basetemp_cache(tmp_path_factory, "ybrowse-grch37")
    entries: dict[str, Path] = {}

    def get(contig: str) -> Path:
        if contig not in entries:

            def build(root: Path) -> None:
                with pytest.MonkeyPatch.context() as mp:
                    install_tool_version_cache(mp)
                    library_with_grch37(root, contig)
                    _write_y_bam(root / "sample.bam", contig)

            entries[contig] = atomic_fixture_cache(
                cache_root,
                f"ybrowse-grch37-lib-v1:{contig}".encode(),
                source_files=(_THIS_FILE,),
                tools=("samtools", "bcftools", "tabix"),
                names=(
                    "library",
                    "sample.bam",
                    "sample.bam.bai",
                ),
                build=build,
            )
        return entries[contig]

    return get


def library_with_grch37(
    tmp_path: Path, name: str = "Y", *, name_fasta: bool = True
) -> tuple[Path, Path]:
    """A library holding a GRCh37 FASTA and the GRCh37 sites lifted from ROWS,
    the FASTA named with --ref, or found in the library's genomes folder."""
    library = tmp_path / "library"
    fasta = grch37_y(library / "genomes" / "b37.fa", name)
    chain = tmp_path / "test.chain"
    chain.write_text(CHAIN, encoding="utf-8")
    fast_run_wgsextract(
        "ref", "ybrowse", "--install", "--grch37",
        "--snapshot", str(mini_snapshot(tmp_path / "mini.vcf", ROWS)),
        "--chain", str(chain), "--ref", str(fasta if name_fasta else library),
    )  # fmt: skip
    return library, fasta


@pytest.mark.parametrize(
    ("source", "target", "source_start", "query_start", "first", "last"),
    [(100, 150, 10, 50, 100, 97), (150, 100, 96, 86, 14, 11)],
    ids=["forward-chain", "reverse-chain"],
)
def test_1927_y_chain_with_unmapped_first_base_keeps_block_edges(
    tmp_path, source, target, source_start, query_start, first, last
):
    chain = tmp_path / "y.chain"
    chain.write_text(
        f"chain 90 chrY {source} + {source_start} {source_start + 4} "
        f"Y {target} - {query_start} {query_start + 4} 1\n4\n",
        encoding="ascii",
    )
    lifter = YLiftOver(chain, lengths=(source, target))

    assert lifter.place(source_start) == "unlifted"
    assert lifter.place(source_start + 1) == (first, True)
    assert lifter.place(source_start + 4) == (last, True)
    assert lifter.place(source_start + 5) == "unlifted"


@needs_htslib
def test_issue_1186_grch37_install_lifts_checks_and_counts_every_allele(tmp_path):
    library, _ = library_with_grch37(tmp_path, name_fasta=False)
    directory, manifest = ybrowse_grch37.installed_grch37(library)
    with gzip.open(directory / "sites.vcf.gz", "rt", encoding="utf-8") as stream:
        records = [line.split("\t") for line in stream if not line.startswith("#")]
    assert [r[1:5] + [r[7].rstrip()] for r in records] == [
        ["111", "SYN_ALIAS;SYN_C", "A", "C", "HG=R-C,R-C2;ISOGG=R1;AA=A"],
        # GRCh37 has the GRCh38 ALT: the alleles swap, the ancestral allele stays.
        ["121", "SYN_INV", "T", "A", "HG=R-INV;AA=A"],
        # A reverse-strand block complements the alleles and AA.
        ["5050", "SYN_REV", "T", "C", "HG=R-REV;AA=T"],
    ]
    assert manifest["counts"] == {
        "grch38_alleles": 12,
        "unlifted": 1,
        "multi_hit_or_off_Y": 1,
        "reverse_strand": 1,
        "ref_alt_inverted": 1,
        "neither_allele_matches": 1,
        "grch37_reference_N": 1,
        "many_to_one": 5,
        "conflicting_ref": 0,
        "grch37_alleles": 3,
    }
    assert manifest["liftover"]["kind"] == "user-supplied"
    assert manifest["reference"]["fasta"] == "b37.fa"
    # A chain between other builds is refused, leaving the lifted sites as they were.
    wrong = tmp_path / "wrong.chain"
    wrong.write_text(CHAIN.replace(f"Y {Y37}", f"Y {Y37 + 1}"), encoding="utf-8")
    with pytest.raises(WGSExtractError, match="not a chain between these builds"):
        fast_run_wgsextract(
            "ref", "ybrowse", "--install", "--grch37", "--chain", str(wrong),
            "--ref", str(library),
        )  # fmt: skip
    assert ybrowse_grch37.installed_grch37(library)[0] == directory
    # A missing provenance field is diagnosed as an invalid resource and
    # re-deriving the same snapshot repairs it in place.
    manifest_path = directory / "manifest.json"
    incomplete = json.loads(manifest_path.read_text(encoding="utf-8"))
    del incomplete["liftover"]["name"]
    manifest_path.write_text(json.dumps(incomplete), encoding="utf-8")
    with pytest.raises(WGSExtractError, match="Invalid GRCh37 yBrowse resource"):
        ybrowse_grch37.installed_grch37(library)
    fast_run_wgsextract(
        "ref", "ybrowse", "--install", "--grch37",
        "--chain", str(tmp_path / "test.chain"), "--ref", str(library),
    )  # fmt: skip
    assert ybrowse_grch37.installed_grch37(library) == (directory, manifest)
    # A different GRCh38 snapshot leaves the lifted sites stale until re-derived.
    ybrowse.install_snapshot(library, mini_snapshot(tmp_path / "new.vcf", ROWS[:2]))
    with pytest.raises(WGSExtractError, match="no longer installed.*--grch37"):
        ybrowse_grch37.installed_grch37(library)


@needs_htslib
@pytest.mark.parametrize(
    ("name", "index_crash"),
    [
        pytest.param("Y", False, id="Y"),
        pytest.param("chrY", False, id="chrY"),
        pytest.param(
            "chrY",
            True,
            id="chrY-index-crash",
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="Uses sambamba on Linux"
            ),
        ),
    ],
)
def test_issue_1186_grch37_targeted_call_annotates_lifted_markers(
    tmp_path, monkeypatch, caplog, _cached_grch37_libraries, name, index_crash
):
    cached = _cached_grch37_libraries(name)
    library = tmp_path / "library"
    _copy_tree(cached / "library", library)
    reference = library / "genomes" / "b37.fa"
    monkeypatch.setitem(settings, "reference_library", str(library))
    bam_path = tmp_path / "sample.bam"
    shutil.copy2(cached / "sample.bam", bam_path)
    shutil.copy2(cached / "sample.bam.bai", tmp_path / "sample.bam.bai")
    bam = str(bam_path)
    if index_crash:
        fake_sambamba(
            tmp_path, monkeypatch, "os.kill(os.getpid(), signal.SIGSEGV)\n",
            subcommand="index",
        )  # fmt: skip
    out = tmp_path / "output"
    fast_run_wgsextract(
        "call", "y", "--ybrowse", "--input", bam, "--ref", str(reference),
        "--outdir", str(out), "--threads", "2",
    )  # fmt: skip
    if index_crash:
        assert (
            caplog.text.count(
                "sambamba index crashed (SIGSEGV); retrying once with samtools index"
            )
            == 1
        )
    output = out / "sample_Y_ybrowse.vcf.gz"
    records, header = _read_vcf_records_and_header(output)
    assert "111\tSYN_ALIAS;SYN_C\tA\tC\tR-C,R-C2\tR1\tA\t1" in records
    assert "121\tSYN_INV\tT\tA\tR-INV\t.\tA\t0" in records
    # No reads cover the reverse-strand marker: it stays uncalled.
    assert not any(r.startswith("5050\t") and not r.endswith("\t.") for r in records)
    assert {r.split("\t")[0] for r in records} <= {"111", "121", "5050"}
    assert f'##copyright="{ybrowse.COPYRIGHT}"' in header
    assert '##ybrowse_liftover_chain="test.chain"' in header
    assert f"##ybrowse_scope={ybrowse_grch37.SCOPE};" in header
    counts = json.loads(header.split("##ybrowse_liftover_counts=")[1].split("\n")[0])
    assert counts["grch37_alleles"] == 3


@needs_htslib
def test_issue_1186_missing_chain_needs_download_and_installs_nothing(tmp_path):
    """#2609: the chain comes from the reference bootstrap, never a download."""
    library = tmp_path / "library"
    ybrowse.install_snapshot(library, mini_snapshot(tmp_path / "mini.vcf", ROWS))
    with pytest.raises(
        WGSExtractError, match="GRCh38_to_GRCh37.chain.gz.*ref bootstrap"
    ):
        fast_run_wgsextract(
            "ref", "ybrowse", "--install", "--grch37", "--ref", str(library)
        )
    assert (
        ybrowse_grch37.library_chain(library) == library / "GRCh38_to_GRCh37.chain.gz"
    )
    # A library copy that isn't the bootstrap's pinned chain is refused, not used.
    ybrowse_grch37.library_chain(library).write_text(CHAIN, encoding="utf-8")
    with pytest.raises(WGSExtractError, match="no pinned GRCh38_to_GRCh37"):
        ybrowse_grch37.lift_chain(library, None)
    assert not (library / "ybrowse" / "hg19").exists()
    with pytest.raises(WGSExtractError, match="No GRCh37 yBrowse resource"):
        ybrowse_grch37.installed_grch37(library)
