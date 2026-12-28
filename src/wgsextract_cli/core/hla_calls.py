"""Read and interpret T1K HLA genotype evidence."""

from collections.abc import Callable
from dataclasses import dataclass

# Genes PharmCAT takes as outside calls, and those worth logging.
PHARMCAT_GENES = ("HLA-A", "HLA-B")


@dataclass(frozen=True)
class HlaCall:
    gene: str
    # Each allele T1K called: its equally likely names, and quality.
    alleles: tuple[tuple[tuple[str, ...], int], ...]

    def diplotype(self, resolve: Callable[[str], str] = str) -> str | None:
        """Both alleles when T1K is confident in each and its tied names agree
        once resolved (e.g. to two fields); homozygous when it found one."""
        called = []
        for names, quality in self.alleles:
            resolved = {resolve(name) for name in names}
            if quality <= 0 or len(resolved) != 1:
                return None
            called.append(resolved.pop())
        if not called:
            return None
        return "/".join(called * 2 if len(called) == 1 else called)


def parse_t1k(genotype_tsv: str) -> list[HlaCall]:
    """T1K's genotype TSV: gene, allele count, then (alleles, abundance,
    quality) for up to two alleles, and secondary alleles."""
    calls = []
    with open(genotype_tsv, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 8:
                continue
            alleles = tuple(
                (tuple(fields[i].split(",")), int(fields[i + 2]))
                for i in (2, 5)[: int(fields[1])]
            )
            if any(not name.strip() for names, _ in alleles for name in names):
                raise ValueError(f"{genotype_tsv}, line {number}: empty allele name")
            calls.append(HlaCall(fields[0], alleles))
    return calls


def two_field(allele: str) -> str:
    """HLA-A*02:01:01:02 -> *02:01, keeping an expression suffix
    (*01:01:01:02N -> *01:01N), as PharmCAT names HLA alleles."""
    name = allele.split("*", 1)[-1]
    suffix = name[-1] if name[-1].isalpha() else ""
    return "*" + ":".join(name.rstrip(suffix).split(":")[:2]) + suffix


def reported_diplotype(call: HlaCall | None) -> str | None:
    """The diplotype `health hla` reports: full resolution where T1K's tied
    names agree, else two fields as for PharmCAT."""
    if call is None:
        return None
    return call.diplotype(lambda a: "*" + a.split("*", 1)[-1]) or call.diplotype(
        two_field
    )
