"""Microarray kits against a real chip, from public data (run weekly: -m remote).

1000 Genomes sample HG00096 has a 30x whole genome (NYGC, GRCh38) and Illumina
Omni 2.5 chip genotypes. This makes kits from 2 Mb of the genome with the real
CLI and a library from `data get bootstrap`, then compares it with the chip by rsID.
Everything is read remotely by region, so the downloads stay small apart from
the bootstrap (~170 MB) and chr20 (~17 MB). The data are region-sized copies in
this repository's release remote-test-data-1, made from the EBI originals by
scripts/build_remote_test_data.sh: EBI's servers kept failing CI.
"""

import json
from pathlib import Path

import pytest
from pyliftover import LiftOver

from tests.cli_helpers import run_cli
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_tools
from wgsextract_cli.commands.dev.benchmark.chip import (
    read_chip_export,
    score_chip,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.liftover_chains import GRCH37_TO_GRCH38_CHAIN
from wgsextract_cli.core.microarray.formats import CONSUMER_FORMATS
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.utils import run_command

pytestmark = [
    pytest.mark.remote,
    needs_tools("bcftools", "samtools", "tabix"),
]

DATA = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/remote-test-data-1"
)
# chr20 of GRCh38_full_analysis_set_plus_decoy_hla.fa (1000 Genomes), BGZF.
GRCH38 = f"{DATA}/GRCh38_chr20.fa.gz"
# chr20:10-12 Mb of HG00096.final.cram (NYGC 30x, ERR3240114).
HG00096_CRAM = f"{DATA}/HG00096.chr20_10-12Mb.cram"
# HG00096 and HG00097 around that stretch, from the 1000 Genomes Omni 2.5 chips.
OMNI = f"{DATA}/omni.HG00096_HG00097.20_9.9-12.1Mb.vcf.gz"
REGION_HG38 = "chr20:10000000-12000000"
# The same stretch in GRCh37, with a margin; match by rsID, not position.
REGION_HG19 = "20:9900000-12100000"
MIN_MARKERS = 200
MIN_CONCORDANCE = 0.98
Y_ONLY_FORMATS = {
    n for n in CONSUMER_FORMATS if n.startswith("FTDNA_") and n.endswith("Y")
}


def _run(cmd: list[str], cwd: Path) -> str:
    """Run a step (expanding tool wrappers); a failure shows the step's own output."""
    res = run_command(cmd, capture_output=True, check=False, cwd=cwd)
    if res.returncode != 0:
        pytest.fail(
            f"{' '.join(map(str, cmd))} exited {res.returncode}:\n"
            f"{res.stderr or ''}{res.stdout or ''}"
        )
    return str(res.stdout)


def _run_cli(*argv: str) -> None:
    code, stdout, stderr = run_cli(list(argv))
    if code != 0:
        pytest.fail(f"wgsextract {' '.join(argv)} exited {code}:\n{stderr}{stdout}")


def _in_called_region(chrom: str, pos: str, lifter: LiftOver) -> bool:
    hits = lifter.convert_coordinate(f"chr{chrom}", int(pos) - 1)
    if not hits or len(hits) != 1:
        return False
    target, position, strand, _ = hits[0]
    return target == "chr20" and strand == "+" and 9_999_999 <= position < 12_000_000


def _score_all_exports(
    outdir: Path,
    stem: str,
    chip_file: Path,
    control_file: Path,
    report_file: Path,
) -> None:
    chip = read_chip_export(chip_file, "CombinedKit")
    control_chip = read_chip_export(control_file, "CombinedKit")
    reports = {}
    for name in ("CombinedKit", *CONSUMER_FORMATS):
        # Vendor files are zipped (<stem>_<format>.zip); the CombinedKit stays plain.
        suffix = ".txt" if name == "CombinedKit" else ".zip"
        paths = list(outdir.rglob(f"{stem}_{name}{suffix}"))
        assert len(paths) == 1, (name, paths)
        calls = read_chip_export(paths[0], name)
        score = score_chip(calls, chip)
        control = score_chip(calls, control_chip)
        reports[name] = {
            "matched_sample": score.as_dict(),
            "different_sample": control.as_dict(),
        }
    report_file.write_text(
        json.dumps(reports, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    print(json.dumps(reports, indent=2))
    for name, report in reports.items():
        if name in Y_ONLY_FORMATS:
            continue  # No Y markers in a chr20 slice.
        matched = report["matched_sample"]["total"]
        negative = report["different_sample"]["total"]
        minimum = (
            MIN_MARKERS
            if name == "CombinedKit"
            else MIN_MARKERS // 2
            if name == "23andMe_V5"
            else 20
        )
        assert matched["chromosome_mismatch"] == 0, name
        assert matched["called"] >= minimum, name
        assert matched["call_rate"] >= 0.90, name
        assert matched["concordance"] >= MIN_CONCORDANCE, name
        assert negative["called"] >= minimum, name
        assert negative["concordance"] < 0.90, name


@network_options("full", False)
def test_kit_from_hg00096_matches_its_omni_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    samtools, bcftools = get_tool_path("samtools"), get_tool_path("bcftools")
    library = tmp_path / "reference"
    _run_cli("data", "get", "bootstrap", "--ref", str(library))
    # chr20 of the reference NYGC aligned to, as the library's genome.
    (library / "genomes").mkdir(exist_ok=True)
    fasta = library / "genomes" / "GRCh38_chr20.fa"
    fasta.write_text(
        _run([samtools, "faidx", GRCH38, "chr20"], tmp_path),
        encoding="utf-8",
        newline="\n",
    )
    _run([samtools, "faidx", str(fasta)], tmp_path)
    # The 2 Mb slice of HG00096's 30x CRAM (htslib fetches it by region).
    bam = tmp_path / "HG00096.bam"
    _run(
        [samtools, "view", "-b", "-T", GRCH38, "-o", str(bam)]
        + [HG00096_CRAM, REGION_HG38],
        tmp_path,
    )
    _run([samtools, "index", str(bam)], tmp_path)

    config = tmp_path / "config.toml"
    config.write_text(
        f'reference_library = "{library.as_posix()}"\n'
        + state_directory_setting(tmp_path),
        encoding="utf-8",
        newline="\n",
    )
    outdir = tmp_path / "kit"
    formats = ",".join(
        name.lower().replace("23andme_snps_api", "23andme_api")
        for name in CONSUMER_FORMATS
    )
    _run_cli(
        "--config", str(config), "microarray", "make", "--formats", formats,
        "-r", REGION_HG38, "--input", str(bam), "--ref", str(fasta),
        "--outdir", str(outdir), "--threads", "2",
    )  # fmt: skip
    # Independent chip truth, including a different-sample negative control.
    # The query has the same four-column layout as CombinedKit. Missing truth
    # and kit genotypes remain visible rather than disappearing from call rate.
    chip_rows = _run(
        [bcftools, "query", "-s", "HG00096,HG00097", "-r", REGION_HG19]
        + ["-f", "%ID\t%CHROM\t%POS[\t%TGT]\n", OMNI],
        tmp_path,
    )
    truth_rows: list[str] = []
    control_rows: list[str] = []
    # Reference bootstrap v1's Ensembl chain, contigs renamed chrN (#2609).
    lifter = LiftOver(str(library / GRCH37_TO_GRCH38_CHAIN.name))
    for row in chip_rows.splitlines():
        rsid, chrom, pos, genotype, control = row.split("\t")
        # Determine eligibility from the independent chip coordinates/chain,
        # never from which markers the generated kit happened to call.
        if rsid.startswith("rs") and _in_called_region(chrom, pos, lifter):
            truth_rows.append(f"{rsid}\t{chrom}\t{pos}\t{genotype}\n")
            control_rows.append(f"{rsid}\t{chrom}\t{pos}\t{control}\n")
    chip_file, control_file = tmp_path / "chip.tsv", tmp_path / "control.tsv"
    chip_file.write_text("".join(truth_rows), encoding="utf-8", newline="\n")
    control_file.write_text("".join(control_rows), encoding="utf-8", newline="\n")
    # All layouts must actually have independently measured overlap. A no-call
    # kit must not pass merely because its called-only concordance is undefined.
    _score_all_exports(
        outdir, "HG00096", chip_file, control_file, tmp_path / "chip-concordance.json"
    )
