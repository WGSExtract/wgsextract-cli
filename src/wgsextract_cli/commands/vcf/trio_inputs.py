"""Verify and select the three input VCF samples before joining coordinates."""

from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.ref_library.assets import fasta_index_build, read_fai_lengths
from wgsextract_cli.core.region_selection import (
    comma_region_items,
    format_region,
    region_coordinates,
)
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.core.variant_files import (
    ensure_vcf_indexed,
    ensure_vcf_prepared,
    rename_vcf_chromosomes,
)
from wgsextract_cli.core.vcf_headers import (
    AssemblyEvidence,
    Contig,
    match_contig_names,
    vcf_sample_index,
    verify_common_assembly,
)


@dataclass(frozen=True)
class TrioInput:
    path: str
    prepared: str
    header: str
    sample: str

    def _index_regions(self, region: str | None, mapping: dict[str, str]) -> list[str]:
        if not region or Path(self.prepared).suffix.lower() not in {".gz", ".bgz"}:
            return []
        source_names = {target: source for source, target in mapping.items()}
        translated = []
        for interval in comma_region_items(region):
            name, start, end = region_coordinates(interval)
            if name not in source_names:
                # Leave complex regions or undeclared contigs to the merge.
                return []
            translated.append(
                format_region(source_names[name], start, end, brace_contigs=True)
            )
        # Indexed -r includes records overlapping the region, notably gVCF
        # blocks that start before the requested variant.
        return ["-r", ",".join(translated)]

    def select(
        self, work: str, role: str, region: str | None, mapping: dict[str, str]
    ) -> str:
        # Use a file so commas and a leading caret in names aren't interpreted
        # by bcftools as sample-list or exclusion syntax.
        names = Path(work, f"{role}.samples")
        names.write_text(f"{self.sample}\n", encoding="utf-8", newline="\n")
        out = str(Path(work, f"{role}.vcf.gz"))
        # Site FILTER belongs to the source, not a particular sample after merge.
        run_command(
            [
                "bcftools",
                "view",
                *self._index_regions(region, mapping),
                "-S",
                names,
                "-f",
                "PASS,.",
                "-Oz",
                "-o",
                out,
                self.prepared,
            ],
            capture_output=True,
        )
        ensure_vcf_indexed(out)
        return rename_vcf_chromosomes(
            out, [(a, b) for a, b in mapping.items() if a != b], work
        )


def read_trio_input(path: str, selected: str | None, role: str) -> TrioInput:
    # With an index, bcftools can fill in missing contig declarations.
    prepared = (
        path if Path(path).suffix.lower() == ".bcf" else ensure_vcf_prepared(path)
    )
    header = run_command(
        ["bcftools", "view", "--no-version", "-h", prepared], capture_output=True
    ).stdout
    samples = header.rstrip("\n").splitlines()[-1].split("\t")[9:]
    index = vcf_sample_index(samples, selected, label=role, option=f"--{role}-sample")
    return TrioInput(path, prepared, header, samples[index])


def _reference_evidence(
    reference: str, vcfs: dict[str, AssemblyEvidence]
) -> AssemblyEvidence:
    lengths = read_fai_lengths(reference)
    if not lengths:
        raise UsageError(
            f"Missing or unreadable gVCF reference index {reference}.fai; "
            "run samtools faidx."
        )
    md5s: dict[str, str] = {}
    if any(c.md5 for evidence in vcfs.values() for c in evidence.contigs):
        verify_dependencies(["samtools"])
        dictionary = run_command(
            ["samtools", "dict", reference], capture_output=True
        ).stdout
        for line in dictionary.splitlines():
            if line.startswith("@SQ\t"):
                tags = dict(field.split(":", 1) for field in line.split("\t")[1:])
                md5s[tags["SN"]] = tags["M5"].lower()
    return AssemblyEvidence(
        tuple(Contig(name, n, md5s.get(name)) for name, n in lengths.items()),
        fasta_index_build(reference, lengths=lengths),
    )


def verify_trio_inputs(
    inputs: dict[str, TrioInput], reference: str | None
) -> tuple[dict[str, dict[str, str]], dict[str, int | None]]:
    for (a, first), (b, second) in combinations(inputs.items(), 2):
        if first.sample == second.sample and Path(first.path).samefile(second.path):
            raise UsageError(
                f"The {a} and {b} select the same sample {first.sample!r} "
                "from the same VCF; select distinct family members."
            )
    evidence = {
        role: AssemblyEvidence.from_vcf(item.header, f"{role} ({item.path})")
        for role, item in inputs.items()
    }
    if reference:
        evidence["gVCF reference"] = _reference_evidence(reference, evidence)
    verify_common_assembly(evidence)
    target_role = "gVCF reference" if reference else "proband"
    targets = evidence[target_role].by_name()
    mappings = {
        role: match_contig_names(
            evidence[role].by_name(),
            targets,
            label=f"{role} and {target_role}",
        )
        for role in inputs
    }
    current_result().add_metrics(
        **{f"{role}_sample": item.sample for role, item in inputs.items()}
    )
    lengths = {name: contig.length for name, contig in targets.items()}
    for role, mapping in mappings.items():
        for contig in evidence[role].contigs:
            name = mapping.get(contig.name, contig.name)
            if lengths.get(name) is None:
                lengths[name] = contig.length
    return mappings, lengths
