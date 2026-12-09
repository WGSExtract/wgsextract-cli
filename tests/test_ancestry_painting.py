"""`ancestry admixture --paint`: chromosome painting (local ancestry) without
phasing, read from a diploid FASTA, a VCF or a microarray file (#2353)."""

from __future__ import annotations

import csv
import json
import subprocess
from pathlib import Path

import numpy as np
import pytest

from tests.ancestry_helpers import (
    build,
    painting_file,
    raw_23andme,
    reads_bam,
    regions_file,
)
from tests.htslib_helpers import needs_htslib
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry import _dfasta, _painting
from wgsextract_cli.core import ancestry, ancestry_reference, painting
from wgsextract_cli.core.raw.diploid_codes import encode_diploid_pair
from wgsextract_cli.core.result_card import render_card

TRUTH = [0.5, 0.5, 0.0, 0.0, 0.0, 0.0, 0.0]


def _tracts(rng, chrom, pos, q, generations):
    """One chromosome copy's true component at each site, switching as the
    model does."""
    out = np.empty(len(pos), dtype=np.int64)
    switch = np.ones(len(pos))
    for c in np.unique(chrom):
        rows = np.flatnonzero(chrom == c)
        switch[rows] = painting._switch(pos[rows], generations, painting.CM_PER_MB)
        switch[rows[0]] = 1.0
    current = 0
    for i in range(len(pos)):
        if rng.random() < switch[i]:
            current = rng.choice(len(q), p=q)
        out[i] = current
    return out


def _admixed(seed=3, sites=6000, k=3, chromosomes=2, generations=6.0):
    """Sites 20 kb apart on ``chromosomes`` autosomes, well-separated
    component frequencies, and a 50/50 admixed person of components 0 and 1."""
    rng = np.random.default_rng(seed)
    per = sites // chromosomes
    chrom = np.repeat(np.arange(1, chromosomes + 1), per)
    pos = np.tile(np.arange(1, per + 1) * 20_000, chromosomes)
    p = rng.beta(0.3, 0.3, size=(len(pos), k))
    q = np.array([0.5, 0.5] + [0.0] * (k - 2))
    a = _tracts(rng, chrom, pos, q, generations)
    b = _tracts(rng, chrom, pos, q, generations)
    rows = np.arange(len(pos))
    g = (rng.random(len(pos)) < p[rows, a]).astype(int) + (
        rng.random(len(pos)) < p[rows, b]
    ).astype(int)
    return p, chrom, pos, g, np.sort(np.stack([a, b], axis=1), axis=1)


def _called(result, chrom, pos):
    called = np.full((len(pos), 2), -1)
    for s in result.segments:
        sel = (chrom == s.chrom) & (pos >= s.start) & (pos <= s.end)
        called[sel] = sorted((s.first, s.second))
    return called


def test_painting_recovers_known_tracts_from_unphased_calls():
    p, chrom, pos, g, truth = _admixed()
    likelihoods = ancestry.hard_call_likelihoods(g)
    global_fit = ancestry.project(p, likelihoods, bootstrap=0)
    result = painting.paint(p, likelihoods, chrom, pos, global_fit.proportions)
    called = _called(result, chrom, pos)
    assert (called >= 0).all(), "every site belongs to one segment"
    assert (called == truth).all(axis=1).mean() > 0.95
    assert set(result.components) == {0, 1}, (
        "a component ruled out globally is no state"
    )
    assert result.shares.sum() == pytest.approx(1.0)
    assert result.shares[0] == pytest.approx((truth == 0).mean(), abs=0.05)
    assert result.generations in painting.GENERATIONS
    assert 0.9 < result.mean_posterior <= 1.0


def test_painting_from_genotype_likelihoods_matches_hard_calls():
    p, chrom, pos, g, truth = _admixed(seed=5)
    rng = np.random.default_rng(1)
    alt = rng.binomial(20, g / 2)
    likelihoods = ancestry.genotype_likelihoods(20 - alt, alt)
    q = np.array([0.5, 0.5, 0.0])
    result = painting.paint(p, likelihoods, chrom, pos, q)
    assert (_called(result, chrom, pos) == truth).all(axis=1).mean() > 0.95


def test_one_component_paints_everything_with_it():
    p, chrom, pos, g, _ = _admixed()
    result = painting.paint(
        p, ancestry.hard_call_likelihoods(g), chrom, pos, np.array([0.0, 1.0, 0.0])
    )
    assert [(s.first, s.second) for s in result.segments] == [(1, 1), (1, 1)]
    assert result.shares.tolist() == [0.0, 1.0, 0.0]
    assert result.mean_posterior == pytest.approx(1.0)


def test_tempering_softens_the_posteriors_but_keeps_the_tracts():
    p, chrom, pos, g, truth = _admixed(seed=5)
    full = painting.paint(p, np.eye(3)[g], chrom, pos, np.array([0.5, 0.5, 0.0]))
    tempered = painting.paint(
        p, np.eye(3)[g], chrom, pos, np.array([0.5, 0.5, 0.0]), temper=0.3
    )
    assert tempered.mean_posterior < full.mean_posterior
    assert (_called(tempered, chrom, pos) == truth).all(axis=1).mean() > 0.9
    with pytest.raises(ValueError, match="temper"):
        painting.paint(p, np.eye(3)[g], chrom, pos, np.array([0.5, 0.5, 0.0]), temper=0)


def test_sites_out_of_genome_order_are_refused():
    p, chrom, pos, g, _ = _admixed()
    with pytest.raises(ValueError, match="genome order"):
        painting.paint(
            p,
            ancestry.hard_call_likelihoods(g),
            chrom,
            pos[::-1],
            np.array([0.5, 0.5, 0]),
        )


def test_segment_copies_keep_their_track_across_a_change():
    """(A, B) then (B, B): the B copy stays on the second track, so a
    karyogram changes colour only on the track whose ancestry changed."""
    pos = np.arange(1, 7) * 1000
    segments = painting._segments(
        1,
        pos,
        np.array([0, 0, 0, 1, 1, 1]),
        np.array([1, 1, 1, 1, 1, 1]),
        np.ones(6),
    )
    assert [(s.first, s.second) for s in segments] == [(0, 1), (1, 1)]
    segments = painting._segments(
        1,
        pos,
        np.array([0, 0, 0, 0, 0, 0]),
        np.array([1, 1, 1, 0, 0, 0]),
        np.ones(6),
        previous=(1, 0),
    )
    assert [(s.first, s.second) for s in segments] == [(1, 0), (0, 0)]


# --- The command ---------------------------------------------------------------


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    return build(tmp_path_factory.mktemp("painting"), TRUTH, sites_per_contig=1100)


# The regions' genetic regions: Region 1 (the person's first component) is
# Sub-Saharan African, Region 2 (the second) European.
CODES = ("AFR", "EUR", "MID", "CSA", "EAS", "AMR", "OCE", "CSA", "EAS", "OCE")


@pytest.fixture(autouse=True)
def regions(sample, monkeypatch):
    """Painting's v1 regional view, installed beside the test reference, with
    a 12-region v2 view over half the sites beside it that painting must not
    use: the report's view has no chip reference."""
    monkeypatch.setattr(ancestry_reference, "SHA256", sample["sha256"])
    folder = sample["reflib"] / "ancestry"
    dest = folder / ancestry_reference.PAINTING_REGIONS_NAME
    monkeypatch.setattr(
        ancestry_reference,
        "PAINTING_REGIONS_SHA256",
        regions_file(sample, dest, codes=CODES),
    )
    with np.load(folder / ancestry_reference.NAME) as data:
        total = len(data["P7"])
    v2 = folder / ancestry_reference.REGIONS_NAME
    monkeypatch.setattr(
        ancestry_reference,
        "REGIONS_SHA256",
        regions_file(sample, v2, extra=5, seed=9, rows=range(0, total, 2)),
    )
    yield dest
    dest.unlink(missing_ok=True)
    v2.unlink(missing_ok=True)


def dfasta(
    sample: dict,
    path: Path,
    *,
    unread: frozenset[int] = frozenset(),
    codes: dict[int, str] | None = None,
) -> Path:
    """A bgzipped, indexed .dfna of the person: the reference sequence with
    each site's genotype as its diploid code, ``N`` at site indexes ``unread``
    and the given ``codes`` at others."""
    seqs = {c: list(s) for c, s in sample["seqs"].items()}
    for i, ((c, pos, ref, alt), g) in enumerate(
        zip(sample["sites"], sample["genotypes"], strict=True)
    ):
        alleles = (ref + ref, ref + alt, alt + alt)[g]
        code = "N" if i in unread else encode_diploid_pair(alleles[0], alleles[1])
        seqs[sample["contigs"][c - 1]][pos - 1] = (codes or {}).get(i, code)
    plain = path.with_suffix("")
    with plain.open("w", encoding="utf-8", newline="\n") as f:
        for contig, seq in seqs.items():
            f.write(f">{contig}\n")
            text = "".join(seq)
            f.writelines(text[i : i + 80] + "\n" for i in range(0, len(text), 80))
    subprocess.run(["bgzip", "-f", str(plain)], check=True)
    subprocess.run(["samtools", "faidx", str(path)], check=True)
    return path


def _run(sample: dict, input: Path, outdir: Path, **kwargs):
    params = api.AncestryAdmixtureParams(
        input=input,
        ref=sample["fasta"],
        build="hg38",
        bootstrap=0,
        threads=2,
        outdir=outdir,
        **kwargs,
    )
    return api.ancestry.admixture(params, check=False)


def _segments(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


@needs_htslib
def test_dfasta_input_is_read_like_the_vcf_calls(tmp_path, sample):
    unread = frozenset(range(0, 3300, 10))
    path = dfasta(sample, tmp_path / "person.dfna.gz", unread=unread)
    reference = ancestry_reference.load(str(sample["reflib"]))
    genotypes = _dfasta.dfasta_genotypes(str(path), reference, tmp_path, build="hg38")
    sites = reference.sites("hg38")
    expected = [i for i in range(len(sites.pos)) if i not in unread]
    assert genotypes.rows.tolist() == sites.index[expected].tolist()
    assert genotypes.likelihoods.argmax(axis=1).tolist() == [
        int(sample["genotypes"][i]) for i in expected
    ]


@needs_htslib
def test_dfasta_deletions_are_unread_and_insertion_flags_are_read(tmp_path, sample):
    """A deletion (``-``) or het deletion (B, D, H, V) is no call; a lowercase
    base only flags an insertion after the site, whose own call stands."""
    reference = ancestry_reference.load(str(sample["reflib"]))
    sites = reference.sites("hg38")
    deleted = {0: "-", 1: "B", 2: "D", 3: "H", 4: "V"}
    flagged = {}
    for i in range(5, 9):
        ref, alt = sample["sites"][i][2:]
        alleles = (ref + ref, ref + alt, alt + alt)[int(sample["genotypes"][i])]
        flagged[i] = encode_diploid_pair(alleles[0], alleles[1]).lower()
    path = dfasta(sample, tmp_path / "person.dfna.gz", codes={**deleted, **flagged})
    genotypes = _dfasta.dfasta_genotypes(str(path), reference, tmp_path, build="hg38")
    read = set(genotypes.rows.tolist())
    assert not read & set(sites.index[list(deleted)].tolist())
    assert set(sites.index[list(flagged)].tolist()) <= read
    calls = dict(
        zip(
            genotypes.rows.tolist(),
            genotypes.likelihoods.argmax(axis=1).tolist(),
            strict=True,
        )
    )
    assert [calls[int(sites.index[i])] for i in flagged] == [
        int(sample["genotypes"][i]) for i in flagged
    ]


@needs_htslib
def test_paint_writes_segments_metrics_and_a_karyogram(tmp_path, sample):
    path = dfasta(sample, tmp_path / "person.dfna.gz")
    result = _run(sample, path, tmp_path / "out", paint="continental")
    assert result.exit_code == 0, result.error
    table = tmp_path / "out" / "person.ancestry.painting.tsv"
    rows = _segments(table)
    assert rows and {r["chromosome"] for r in rows} == {"1", "2", "3"}
    painted = {r["copy_1"] for r in rows} | {r["copy_2"] for r in rows}
    assert painted == {"Sub-Saharan African", "European"}
    metrics = result.metrics
    assert metrics["ancestry_painting_view"] == "continental"
    assert metrics["ancestry_painting_sites"] == 3300
    assert metrics["ancestry_painting_sub_saharan_african"] == pytest.approx(
        0.5, abs=0.1
    )
    assert metrics["ancestry_painting_sub_saharan_african"] + metrics[
        "ancestry_painting_european"
    ] == pytest.approx(1.0, abs=1e-3)
    assert any(o.role == "ancestry_painting" for o in result.outputs)
    card = render_card(result)
    assert "Chromosome painting: Continental" in card
    assert "isn't phased" in card


def test_continental_groups_are_sample_weighted_means_of_their_regions(sample, regions):
    groups, components = _painting.continental_groups(
        ancestry_reference.RegionalReference(regions)
    )
    p = ancestry_reference.RegionalReference(regions).frequencies()
    names = [c.name for c in components]
    assert names[:3] == [
        "Sub-Saharan African",
        "European",
        "Middle Eastern and North African",
    ]
    assert np.allclose(groups[:, 0], p[:, 0])
    csa = names.index("Central and South Asian")
    assert np.allclose(groups[:, csa], (p[:, 3] + p[:, 7]) / 2)
    assert components[csa].top_populations == {"Region 4": 10.0, "Region 8": 10.0}


@needs_htslib
def test_regions_are_painted_with_the_regions(tmp_path, sample):
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, tmp_path / "out", paint="regions")
    assert result.exit_code == 0, result.error
    rows = _segments(tmp_path / "out" / "kit.ancestry.painting.tsv")
    assert {r["copy_1"] for r in rows} | {r["copy_2"] for r in rows} <= {
        f"Region {j}" for j in range(1, 11)
    }
    assert "Chromosome painting: Regions" in render_card(result)


@needs_htslib
def test_microarray_kit_is_painted(tmp_path, sample):
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, tmp_path / "out", paint="continental")
    assert result.exit_code == 0, result.error
    assert (tmp_path / "out" / "kit.ancestry.painting.tsv").is_file()


@needs_htslib
@pytest.mark.parametrize("view", ["continental", "regions"])
def test_painting_needs_its_regions(tmp_path, sample, regions, view):
    regions.unlink()
    raw = raw_23andme(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, tmp_path / "out", paint=view)
    assert result.exit_code != 0
    assert "regions it paints with" in str(result.error)
    assert not (tmp_path / "out" / "kit.ancestry.tsv").exists()


@needs_htslib
def test_bam_is_painted_through_a_dfasta_made_once_and_reused(tmp_path, sample):
    # The gVCF call needs the reference's build confirmed to choose ploidy.
    fasta = sample["fasta"]
    subprocess.run(
        [
            "samtools",
            "dict",
            "-a",
            "GRCh38",
            "-o",
            str(fasta.with_suffix(".dict")),
            str(fasta),
        ],
        check=True,
    )
    bam = reads_bam(sample, tmp_path / "person.bam", depth=20)
    out = tmp_path / "out"
    first = _run(sample, bam, out, paint="continental")
    assert first.exit_code == 0, first.error
    made = out / "person.dfna.gz"
    assert made.is_file() and Path(f"{made}.fai").is_file()
    assert any(o.role == _dfasta.ROLE for o in first.outputs)
    # Making the dFASTA doesn't add raw to-fasta's metrics to the run's.
    assert "sample" not in first.metrics
    assert all(not k.startswith(("called_", "total_")) for k in first.metrics)
    assert (out / "person.ancestry.painting.tsv").is_file()
    stamp = made.stat().st_mtime_ns

    again = _run(sample, bam, out, paint="continental")
    assert again.exit_code == 0, again.error
    assert made.stat().st_mtime_ns == stamp, "the existing dFASTA is reused"
    assert any(i.role == _dfasta.ROLE for i in again.inputs)
    assert set(again.metrics) == set(first.metrics)


@needs_htslib
def test_without_paint_a_bam_is_read_directly(tmp_path, sample):
    bam = reads_bam(sample, tmp_path / "person.bam", depth=8, sites=2500)
    result = _run(sample, bam, tmp_path / "out")
    assert result.exit_code == 0, result.error
    assert not (tmp_path / "out" / "person.dfna.gz").exists()
    assert "ancestry_painting_sites" not in result.metrics


def _chip_kit(sample: dict, path: Path) -> Path:
    """The person's kit: its strand-checkable sites are about 73% of the
    reference's, chip density once the threshold is raised to 90% (the
    fixture has too few sites for a real chip's 12-20% to pass the minimum)."""
    return raw_23andme(sample, path)


@needs_htslib
def test_chip_kit_is_painted_with_the_chip_reference(
    tmp_path, sample, regions, monkeypatch
):
    monkeypatch.setattr(_painting, "CHIP_DENSITY", 0.9)
    dest = sample["reflib"] / "ancestry" / ancestry_reference.PAINTING_NAME
    base = sample["reflib"] / "ancestry" / ancestry_reference.NAME
    monkeypatch.setattr(
        ancestry_reference, "PAINTING_SHA256", painting_file(regions, dest, base)
    )
    try:
        raw = _chip_kit(sample, tmp_path / "kit.txt")
        result = _run(sample, raw, tmp_path / "out", paint="continental")
    finally:
        dest.unlink()
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_reference"] == "chip"
    assert result.metrics["ancestry_painting_sites"] == result.metrics["ancestry_sites"]
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    roles = {record["role"] for record in manifest["inputs"]}
    assert "ancestry_painting_reference" in roles


@needs_htslib
def test_chip_kit_without_the_chip_reference_paints_the_base_sites(
    tmp_path, sample, monkeypatch
):
    monkeypatch.setattr(_painting, "CHIP_DENSITY", 0.9)
    raw = _chip_kit(sample, tmp_path / "kit.txt")
    result = _run(sample, raw, tmp_path / "out", paint="continental")
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_reference"] == "base"


@needs_htslib
def test_whole_genome_density_paints_the_base_sites(
    tmp_path, sample, regions, monkeypatch
):
    dest = sample["reflib"] / "ancestry" / ancestry_reference.PAINTING_NAME
    base = sample["reflib"] / "ancestry" / ancestry_reference.NAME
    monkeypatch.setattr(
        ancestry_reference, "PAINTING_SHA256", painting_file(regions, dest, base)
    )
    try:
        person = dfasta(sample, tmp_path / "person.dfna.gz")
        result = _run(sample, person, tmp_path / "out", paint="continental")
    finally:
        dest.unlink()
    assert result.exit_code == 0, result.error
    assert result.metrics["ancestry_painting_reference"] == "base"
