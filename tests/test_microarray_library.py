"""microarray on a library set up the normal way (`ref bootstrap` + a genome).

The test genome ships its own target file, so the rest of the suite never ran
microarray against a library: there it once resolved the bootstrap's chrY-only
SNP set as its target and wrote kits of nothing but no-calls. This builds a small
library with bootstrap v1's layout (chip templates, prebuilt all-sites targets,
chains) and runs the command end to end (#2609).
"""

import gzip
import json
import random
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.microarray_helpers import install_all_sites, kit_text
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    cached_eager_parser,
    cached_lazy_parser,
    fast_bgzip_index_text,
    run_cli_in_process,
)

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

# rsID, GRCh37 position on chr1, and the sample's genotype there.
MARKERS = [("rs101", 1000, "AC"), ("rs102", 2000, "CC"), ("rs103", 3000, "AA")]


@pytest.fixture(autouse=True)
def _fast_microarray_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_fast_htslib_queries(monkeypatch)
    from wgsextract_cli.cli import parser as cli_parser

    real_build_parser = cli_parser.build_parser

    def _cached_build_parser(*, lazy: bool = False):
        monkeypatch.setattr(cli_parser, "build_parser", real_build_parser)
        try:
            return cached_lazy_parser() if lazy else cached_eager_parser()
        finally:
            monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)

    monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)


def _library(root: Path) -> tuple[Path, str]:
    """A reference library: genomes/hg19.fa (a 5 kb chr1, each marker an A) and
    the 23andMe v3 chip template, as `ref bootstrap` lays them out."""
    rng = random.Random(7)
    seq = [rng.choice("ACGT") for _ in range(5000)]
    for _, pos, _ in MARKERS:
        seq[pos - 1] = "A"
    genomes = root / "genomes"
    genomes.mkdir(parents=True)
    fasta = write_fasta(genomes / "hg19.fa", {"chr1": "".join(seq)}, assembly="GRCh37")
    templates = root / "microarray" / "raw_file_templates"
    (templates / "head").mkdir(parents=True)
    (templates / "body").mkdir()
    (templates / "head" / "23andMe_V3.txt").write_text(
        "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8"
    )
    (templates / "body" / "23andMe_V3.txt").write_text(
        "".join(f"{rsid}\t1\t{pos}\t\n" for rsid, pos, _ in MARKERS), encoding="utf-8"
    )
    # The bootstrap's Y-SNP set: once resolved as the genome-wide target.
    fast_bgzip_index_text(
        root / "snps_hg19.vcf.gz",
        "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=59373566>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chrY\t7000000\tSYN_Y1\tG\tA\t.\tPASS\t.\n",
    )
    return fasta, "".join(seq)


def _sample_bam(root: Path, seq: str) -> str:
    """40 reads over each marker carrying the MARKERS genotypes."""
    lines = ["@SQ\tSN:chr1\tLN:5000", "@RG\tID:s\tSM:sample"]
    for rsid, pos, genotype in MARKERS:
        for i in range(40):
            start = pos - 60 + i
            read = list(seq[start - 1 : start - 1 + 100])
            read[pos - start] = genotype[i % 2]
            lines.append(
                f"{rsid}_{i}\t0\tchr1\t{start}\t60\t100M\t*\t0\t0\t{''.join(read)}\t"
                f"{'I' * 100}\tRG:Z:s"
            )
    return sam_to_bam(lines, root / "sample.bam")


def _identity_chain(path: Path) -> None:
    """A liftover chain under which the 5 kb chr1 keeps its coordinates."""
    path.write_bytes(
        gzip.compress(b"chain 1 chr1 5000 + 0 5000 chr1 5000 + 0 5000 1\n5000\n\n")
    )


def _bootstrap(library: Path) -> None:
    """Bootstrap v1's all-sites targets for this chr1 (identical positions on
    GRCh37 and GRCh38 here), from the library's 23andMe v3 template."""
    for build in ("hg19", "hg38"):
        install_all_sites(library, build, formats=("23andMe_V3",))


@pytest.fixture(scope="module")
def _library_inputs(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("microarray-library")
    base = root / "base"
    _, seq = _library(base)
    bootstrapped = root / "bootstrapped"
    shutil.copytree(base, bootstrapped)
    _bootstrap(bootstrapped)
    hs38_dir = root / "hs38"
    hs38_dir.mkdir()
    write_fasta(hs38_dir / "hs38.fa", {"chr1": seq}, assembly="GRCh38")
    bam = _sample_bam(root, seq)
    return SimpleNamespace(
        base=base,
        bootstrapped=bootstrapped,
        hs38_dir=hs38_dir,
        bam=bam,
    )


def _copy_hs38(inputs: SimpleNamespace, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for name in ("hs38.fa", "hs38.fa.fai", "hs38.dict"):
        shutil.copyfile(inputs.hs38_dir / name, dest_dir / name)
    return dest_dir / "hs38.fa"


def _run(
    config: Path,
    bam: str,
    fasta: Path | str,
    outdir: Path,
    *extra: str,
    in_process: bool = True,
) -> SimpleNamespace:
    args = [
        "--config",
        str(config),
        "microarray",
        "--formats",
        "23andme_v3",
        "--input",
        bam,
        "--ref",
        str(fasta),
        "--outdir",
        str(outdir),
        *extra,
    ]
    if not in_process:
        proc = subprocess.run(
            [sys.executable, "-m", "wgsextract_cli.main", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        return SimpleNamespace(
            returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr
        )
    rc, stdout, stderr = run_cli_in_process(args)
    return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def _config(tmp_path: Path, library: Path) -> Path:
    config = tmp_path / "config.toml"
    config.write_text(
        f'reference_library = "{library.as_posix()}"\n'
        + state_directory_setting(tmp_path),
        encoding="utf-8",
    )
    return config


def _kit(path: Path) -> dict[str, str]:
    return {
        line.split("\t")[0]: line.split("\t")[3].strip()
        for line in kit_text(path).splitlines()
        if not line.startswith("#")
    }


EXPECTED = {rsid: genotype for rsid, _, genotype in MARKERS}


def test_microarray_calls_the_chip_markers_on_the_bootstrap_target(
    tmp_path: Path, _library_inputs: SimpleNamespace
) -> None:
    # Real subprocess contract: proves config loading and kit output across a process boundary.
    library = tmp_path / "reference"
    shutil.copytree(_library_inputs.bootstrapped, library)
    fasta = library / "genomes" / "hg19.fa"
    outdir = tmp_path / "out"

    run = _run(
        _config(tmp_path, library),
        _library_inputs.bam,
        fasta,
        outdir,
        in_process=False,
    )

    assert run.returncode == 0, run.stderr
    assert _kit(outdir / "sample_23andMe_V3.zip") == EXPECTED
    # A GRCh37 run reads no chain, and builds no target of its own (#2609).
    assert not list(library.rglob("*_ref.tab.gz"))


def test_2609_a_library_without_bootstrap_v1_is_refused(
    tmp_path: Path, _library_inputs: SimpleNamespace
) -> None:
    library = tmp_path / "reference"
    shutil.copytree(_library_inputs.base, library)
    fasta = library / "genomes" / "hg19.fa"

    run = _run(
        _config(tmp_path, library),
        _library_inputs.bam,
        fasta,
        tmp_path / "out",
        "--json",
    )

    assert run.returncode == 2, run.stderr
    message = json.loads(run.stdout)["error"]["message"]
    assert "reference bootstrap v1" in message and "ref bootstrap" in message
    assert not list(tmp_path.glob("out/*.txt"))


def test_2609_a_legacy_ucsc_chain_is_not_read(
    tmp_path: Path, _library_inputs: SimpleNamespace
) -> None:
    """A UCSC hg38ToHg19 chain an older release fetched is ignored: GRCh38
    input needs the bootstrap's Ensembl GRCh38_to_GRCh37 chain."""
    library = tmp_path / "reference"
    shutil.copytree(_library_inputs.bootstrapped, library)
    _identity_chain(library / "microarray" / "hg38ToHg19.over.chain.gz")
    fasta = _copy_hs38(_library_inputs, library / "genomes")

    run = _run(
        _config(tmp_path, library),
        _library_inputs.bam,
        fasta,
        tmp_path / "out",
        "--json",
    )

    assert run.returncode == 2, run.stderr
    message = json.loads(run.stdout)["error"]["message"]
    assert "GRCh38_to_GRCh37.chain.gz" in message and "ref bootstrap" in message


def test_ref_outside_the_library_still_finds_the_library_liftover_chain(
    tmp_path: Path, _library_inputs: SimpleNamespace
) -> None:
    """#429: `microarray --ref /elsewhere/hs38.fa` on hg38 input failed with
    "none was found in the reference library" although the configured library
    held the chain: the FASTA's directory had become the library."""
    library = tmp_path / "reference"
    shutil.copytree(_library_inputs.bootstrapped, library)
    _identity_chain(library / "microarray" / "GRCh38_to_GRCh37.chain.gz")
    fasta = _copy_hs38(_library_inputs, tmp_path / "elsewhere")
    outdir = tmp_path / "out"

    run = _run(_config(tmp_path, library), _library_inputs.bam, fasta, outdir)

    assert run.returncode == 0, run.stderr
    assert _kit(outdir / "sample_23andMe_V3.zip") == EXPECTED


def test_a_missing_liftover_chain_names_the_directories_searched(
    tmp_path: Path, _library_inputs: SimpleNamespace
) -> None:
    """#429: the error said only "the reference library", not where it looked."""
    library = tmp_path / "reference"
    shutil.copytree(_library_inputs.bootstrapped, library)
    fasta = _copy_hs38(_library_inputs, tmp_path / "elsewhere")

    run = _run(
        _config(tmp_path, library),
        _library_inputs.bam,
        fasta,
        tmp_path / "out",
        "--json",
    )

    assert run.returncode == 2, run.stderr
    error = json.loads(run.stdout)["error"]
    assert error["kind"] == "usage"
    message = error["message"].replace("\\", "/")
    assert "GRCh38_to_GRCh37.chain.gz" in message
    assert (tmp_path / "elsewhere").as_posix() in message
    assert library.as_posix() in message


def test_files_beside_an_outside_fasta_come_before_the_library(
    tmp_path: Path, _library_inputs: SimpleNamespace
) -> None:
    """#429 review: a chain beside an outside FASTA (an older library layout)
    is found before the configured library; the all-sites target still comes
    from the configured library's bootstrap, and nothing is built."""
    library = tmp_path / "reference"
    shutil.copytree(_library_inputs.bootstrapped, library)
    elsewhere = tmp_path / "elsewhere"
    shutil.copytree(_library_inputs.base, elsewhere)
    _identity_chain(elsewhere / "microarray" / "GRCh38_to_GRCh37.chain.gz")
    fasta = _copy_hs38(_library_inputs, elsewhere)
    outdir = tmp_path / "out"

    run = _run(_config(tmp_path, library), _library_inputs.bam, fasta, outdir)

    assert run.returncode == 0, run.stderr
    assert _kit(outdir / "sample_23andMe_V3.zip") == EXPECTED
    assert not list(tmp_path.rglob("*_ref.tab.gz"))
    assert not list(library.rglob("*.chain.gz"))
