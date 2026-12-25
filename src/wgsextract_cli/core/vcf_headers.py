"""Sample and assembly evidence from VCF headers."""

import re
from dataclasses import dataclass
from itertools import combinations

from wgsextract_cli.core.builds import (
    build_from_chr1_length,
    build_from_path,
    build_from_reference_header,
    canonical_build,
    vcf_accession_builds,
)
from wgsextract_cli.core.chromosomes import (
    accession_chromosome,
    accession_length,
    different_assemblies,
    of_another_assembly,
    rcrs_beside_chm13,
)
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_files import chromosome_alias_key, header_attributes


def vcf_header_ids(header: str, kind: str) -> set[str]:
    """IDs in structured VCF declarations, independent of attribute order."""
    prefix = f"##{kind}=<"
    return {
        fields["ID"].strip('"')
        for line in header.splitlines()
        if line.startswith(prefix)
        and line.endswith(">")
        and "ID" in (fields := header_attributes(line[len(prefix) : -1]))
    }


def _assembly_build(value: str) -> str | None:
    value = value.strip('"')
    return canonical_build(value, exact=True) or build_from_path(value)


@dataclass(frozen=True)
class Contig:
    name: str
    length: int | None = None
    md5: str | None = None


@dataclass(frozen=True)
class AssemblyEvidence:
    contigs: tuple[Contig, ...]
    build: str | None

    @classmethod
    def from_vcf(cls, header: str, label: str) -> "AssemblyEvidence":
        contigs: list[Contig] = []
        builds: set[str | None] = set(vcf_accession_builds(header))
        for line in header.splitlines():
            key, _, value = line.partition("=")
            if key == "##reference":
                builds.add(build_from_reference_header(value))
            elif key == "##assembly":
                builds.add(_assembly_build(value))
            elif key == "##contig" and value.startswith("<") and value.endswith(">"):
                fields = {
                    k.lower(): v.strip('"')
                    for k, v in header_attributes(value[1:-1]).items()
                }
                if name := fields.get("id"):
                    length_text = fields.get("length", "")
                    length = (
                        int(length_text)
                        if length_text.isdecimal()
                        else accession_length(name)
                    )
                    md5 = fields.get("md5", "").lower()
                    if md5 and not re.fullmatch(r"[a-f0-9]{32}", md5):
                        raise UsageError(f"{label}: invalid contig MD5 for {name}.")
                    contigs.append(Contig(name, length or None, md5 or None))
                if assembly := fields.get("assembly"):
                    builds.add(_assembly_build(assembly))
        lengths = {c.name: c.length for c in contigs if c.length is not None}
        builds.add(build_from_chr1_length(lengths))
        detected = sorted(b for b in builds if b is not None)
        if len(detected) > 1:
            raise UsageError(
                f"{label}: conflicting reference build metadata ({', '.join(detected)})."
            )
        return cls(tuple(contigs), detected[0] if detected else None)

    def by_name(self) -> dict[str, Contig]:
        return {contig.name: contig for contig in self.contigs}


def _same_contig_evidence(a: Contig, b: Contig) -> bool:
    compared = [
        x == y
        for x, y in ((a.length, b.length), (a.md5, b.md5))
        if x is not None and y is not None
    ]
    return bool(compared) and all(compared)


def match_contig_names(
    source: dict[str, Contig], target: dict[str, Contig], *, label: str
) -> dict[str, str]:
    """Pair exact names first, disambiguating aliases by length or digest."""
    a, b = set(source), set(target)
    exact = a & b
    result = {name: name for name in exact}

    def groups(names: set[str]) -> dict[str, list[str]]:
        aliases: dict[str, list[str]] = {}
        for name in names:
            aliases.setdefault(chromosome_alias_key(name), []).append(name)
        return aliases

    left, right = groups(a - exact), groups(b - exact)
    for key in sorted(left.keys() & right.keys()):
        x, y = left[key], right[key]
        if len(x) == len(y) == 1:
            if different_assemblies(x[0], y[0]):
                continue
            result[x[0]] = y[0]
            continue
        candidates = [
            (s, t)
            for s in x
            for t in y
            if not different_assemblies(s, t)
            and _same_contig_evidence(source[s], target[t])
        ]
        unique = {
            s: t
            for s, t in candidates
            if sum(s == other for other, _ in candidates) == 1
            and sum(t == other for _, other in candidates) == 1
        }
        if set(x) - unique.keys() and set(y) - set(unique.values()):
            raise UsageError(
                f"{label}: ambiguous contig aliases "
                f"({', '.join(sorted(x))} vs {', '.join(sorted(y))})."
            )
        result.update(unique)
    return result


def _refuse_conflicting_accessions(
    source: dict[str, Contig], target: dict[str, Contig], *, label: str
) -> None:
    """Refuse accessions of two assemblies for one chromosome. Pairing leaves
    them apart, but a third input's standard name would match both."""
    accessions: dict[str, list[str]] = {}
    for name in sorted(target):
        if accession_chromosome(name):
            accessions.setdefault(chromosome_alias_key(name), []).append(name)
    for name in sorted(source):
        if not accession_chromosome(name):
            continue
        others = accessions.get(chromosome_alias_key(name), [])
        if others and all(different_assemblies(name, other) for other in others):
            raise UsageError(
                f"Reference build mismatch between {label}: {name} and {others[0]} "
                "are the same chromosome in different assemblies."
            )


def verify_common_assembly(sources: dict[str, AssemblyEvidence]) -> None:
    """Reject contradictions and require affirmative evidence for each pair."""
    dictionaries = {label: item.by_name() for label, item in sources.items()}
    unverified: list[str] = []
    for (left, first), (right, second) in combinations(sources.items(), 2):
        labels = f"{left} and {right}"
        if first.build and second.build and first.build != second.build:
            raise UsageError(
                f"Reference build mismatch: {left} is {first.build}; "
                f"{right} is {second.build}."
            )
        a, b = dictionaries[left], dictionaries[right]
        _refuse_conflicting_accessions(a, b, label=labels)
        shared = match_contig_names(a, b, label=labels)
        unsupported = False
        a_lengths = {name: contig.length for name, contig in a.items()}
        b_lengths = {name: contig.length for name, contig in b.items()}
        for name, target in sorted(shared.items()):
            x, y = a[name], b[target]
            if (
                of_another_assembly(name, target, b_lengths)
                or of_another_assembly(target, name, a_lengths)
                or rcrs_beside_chm13(name, target, first.build or second.build)
            ):
                raise UsageError(
                    f"Reference build mismatch between {labels}: {x.name} and "
                    f"{y.name} are different sequences."
                )
            lengths = x.length is not None and y.length is not None
            digests = x.md5 is not None and y.md5 is not None
            if lengths and x.length != y.length:
                raise UsageError(
                    f"Reference build mismatch between {labels} at {x.name}: "
                    f"contig lengths differ ({x.length} vs {y.length})."
                )
            if digests and x.md5 != y.md5:
                raise UsageError(
                    f"Reference sequence mismatch between {labels} at {x.name}: "
                    "contig MD5 digests differ."
                )
            if not (lengths or digests):
                unsupported = True
        if not (first.build and first.build == second.build) and (
            not shared or unsupported
        ):
            unverified.append(labels)
    if unverified:
        raise UsageError(
            f"Cannot verify a common reference assembly for {'; '.join(unverified)}. "
            "Use inputs with matching build declarations or shared contigs "
            "with matching lengths or MD5 digests."
        )
