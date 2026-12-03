"""Normalize explicitly reported Paraphase gene calls and structural events."""

import re
from collections.abc import Mapping

from wgsextract_cli.core.cyp2d6_calls import pharmcat_copy_numbers
from wgsextract_cli.core.paraphase_document import LocusCall, StructuralEvent

_GENE_CN_FIELDS = {
    "smn1": {"smn1_cn": "SMN1", "smn2_cn": "SMN2"},
    "opn1lw": {"opn1lw_cn": "OPN1LW", "opn1mw_cn": "OPN1MW"},
    "rccx": {
        "cyp21a2_cn": "CYP21A2",
        "cyp21a2p_cn": "CYP21A1P",
        "cyp21a1p_cn": "CYP21A1P",
        "tnxb_cn": "TNXB",
    },
}
_MAIN_GENES = {
    "pms2": "PMS2", "strc": "STRC", "ikbkg": "IKBKG", "ncf1": "NCF1",
    "neb": "NEB", "cfc1": "CFC1", "CYP2D6": "CYP2D6", "GBA": "GBA1",
    "CYP11B1": "CYP11B1", "CFH": "CFH", "CFHR3": "CFHR3",
}  # fmt: skip
_CYP21_VARIANTS = frozenset(
    "G111Vfs I173N I237N IVS2-13A/C>G M240K P31L Q319X R357W V238E V282L".split()
)

# PharmCAT v3.4.0, docs/using/Outside-Call-Format.md: slash separates
# chromosomes, '+' joins copies in cis, and 'x' denotes a copy count.
_STAR = re.compile(r"\*([1-9][0-9]{0,5})(?:\.[0-9]+)?(?:x([2-9]|[1-9][0-9]{1,8}|≥3))?")
_ALLELE = rf"{_STAR.pattern}(?:\+{_STAR.pattern})*"
_DIPLOTYPE = re.compile(rf"{_ALLELE}/{_ALLELE}")


def region_fields(raw: dict[str, object]) -> dict[str, object]:
    # Paraphase 4 puts fields specific to a locus under region_specific_info.
    nested = raw.get("region_specific_info")
    return {**raw, **nested} if isinstance(nested, dict) else raw


def cyp2d6_diplotype(fields: Mapping[str, object], family_cn: int) -> str | None:
    """Use a supplied star call, never assign stars from CN or haplotype IDs."""
    if (
        fields.get("phasing_success") is False
        or fields.get("failed_for_coverage") is True
    ):
        return None
    reported = [
        fields[key] for key in ("genotype", "diplotype") if fields.get(key) is not None
    ]
    if not reported:
        return None
    genotype = reported[0]
    if (
        not isinstance(genotype, str)
        or not _DIPLOTYPE.fullmatch(genotype)
        or any(candidate != genotype for candidate in reported)
        or not _compatible_cyp2d6_cn(genotype, fields.get("gene_cn"), family_cn)
    ):
        return None
    return pharmcat_copy_numbers(genotype)


def _compatible_cyp2d6_cn(genotype: str, cn: object, family_cn: int) -> bool:
    if cn is not None and (type(cn) is not int or not 0 <= cn <= family_cn):
        return False
    # *5 is a whole-gene deletion. Do not reconcile mismatched counts by
    # guessing how a hybrid contributes to Paraphase's gene CN.
    minimum = 0
    open_ended = False
    for star, count in _STAR.findall(genotype):
        if star == "5":
            if count:
                return False
            continue
        minimum += 3 if count == "≥3" else int(count or "1")
        open_ended |= count == "≥3"
    if minimum > family_cn:
        return False
    if cn is None:
        return True
    return cn >= minimum if open_ended else cn == minimum


def _rccx_annotations(fields: Mapping[str, object]) -> list[object]:
    annotations = fields.get("annotated_alleles")
    if (
        fields.get("phasing_success") is True
        and isinstance(annotations, list)
        and len(annotations) == 2
    ):
        return annotations
    return []


def _rccx_cn(annotation: object) -> tuple[int, int, int] | None:
    """Whole gene, pseudogene, and hybrid counts for one RCCX chromosome."""
    if not isinstance(annotation, str):
        return None
    if annotation.startswith("deletion_"):
        return 0, 0, 1
    if annotation == "gene_duplication" or annotation.startswith("duplication_"):
        return 2, 1, 0
    if annotation == "pseudogene_duplication" or annotation.endswith(
        "_pseudogene_duplication"
    ):
        return 1, 2, 0
    # A single documented variant can label a two-copy allele. A list of
    # pseudogene markers can instead indicate a conversion, so leave it unset.
    if annotation in _CYP21_VARIANTS:
        return 1, 1, 0
    return {
        "WT": (1, 1, 0),
        "pseudogene_deletion": (1, 0, 0),
        "gene_deletion": (0, 1, 0),
    }.get(annotation)


def _gene_copy_numbers(
    locus: str, fields: Mapping[str, object], total_cn: int | None
) -> dict[str, int | None]:
    counts: dict[str, int | None] = {}
    keys = _GENE_CN_FIELDS.get(locus, {})
    if locus in _MAIN_GENES:
        keys = {"gene_cn": _MAIN_GENES[locus]}
    for field, gene in keys.items():
        if field in fields:
            count = fields[field]
            if count is None or (type(count) is int and count >= 0):
                counts[gene] = count
    if locus == "rccx" and total_cn is not None:
        # RCCX docs for Paraphase v3.3.1/v4.1.0; count only complete phased
        # annotations consistent with total RCCX CN, and don't count chimeras
        # as intact genes. An ending haplotype is not an independent TNXB CN.
        alleles = [_rccx_cn(annotation) for annotation in _rccx_annotations(fields)]
        if len(alleles) == 2 and (first := alleles[0]) and (second := alleles[1]):
            if sum(first) + sum(second) == total_cn:
                counts.setdefault("CYP21A2", first[0] + second[0])
                counts.setdefault("CYP21A1P", first[1] + second[1])
    return counts


def _structural_events(
    locus: str, fields: Mapping[str, object]
) -> list[StructuralEvent]:
    events: list[StructuralEvent] = []
    fusions = fields.get("fusions_called")
    if isinstance(fusions, dict):
        for haplotype, fusion in sorted(fusions.items()):
            event: StructuralEvent = {"kind": "fusion", "haplotype": haplotype}
            if isinstance(fusion, dict) and isinstance(fusion.get("type"), str):
                event["annotation"] = fusion["type"]
            events.append(event)
    deletions: set[str] = set()
    for key in ("deletion_hap", "deletion_haplotypes"):
        haplotypes = fields.get(key)
        if isinstance(haplotypes, list):
            deletions.update(hap for hap in haplotypes if isinstance(hap, str) and hap)
    events.extend(
        StructuralEvent(kind="deletion_haplotype", haplotype=hap)
        for hap in sorted(deletions)
    )
    if locus == "rccx":
        events.extend(
            StructuralEvent(kind="fusion_deletion", annotation=annotation, allele=i)
            for i, annotation in enumerate(_rccx_annotations(fields), start=1)
            if isinstance(annotation, str) and annotation.startswith("deletion_")
        )
    return events


def add_structured_calls(call: LocusCall, fields: Mapping[str, object]) -> None:
    if counts := _gene_copy_numbers(call["gene"], fields, call["total_cn"]):
        call["gene_copy_numbers"] = counts
    if events := _structural_events(call["gene"], fields):
        call["structural_events"] = events
