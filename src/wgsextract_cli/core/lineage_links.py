"""Public haplogroup tree and frequency-map links."""

from urllib.parse import quote

_UNKNOWN_HAPLOGROUPS = frozenset(
    {
        "na",
        "n/a",
        "unknown",
        "none",
        "unclassified",
        "undetermined",
        "-",
        ".",
        "..",
        "?",
    }
)
_MAX_HAPLOGROUP_LENGTH = 128


def _normalize_haplogroup(haplogroup: str) -> str:
    if any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in haplogroup):
        return ""
    cleaned = haplogroup.strip()
    if (
        not cleaned
        or len(cleaned) > _MAX_HAPLOGROUP_LENGTH
        or cleaned.casefold() in _UNKNOWN_HAPLOGROUPS
    ):
        return ""
    return cleaned


def tree_links(
    haplogroup: str, *, mitochondrial: bool = False
) -> list[tuple[str, str]]:
    """(label, URL) of the public resources showing ``haplogroup``; real endpoints
    only, containing only the URL-encoded haplogroup name. FamilyTreeDNA's mtDNA
    pages use Mitotree names, which match Haplogrep's ``mitotree-rcrs`` tree and
    often PhyloTree's."""
    cleaned = _normalize_haplogroup(haplogroup)
    if not cleaned:
        return []
    value = quote(cleaned, safe="")
    if mitochondrial:
        return [
            ("YFull mtDNA", f"https://www.yfull.com/mtree/{value}/"),
            ("HRAS mtDNA", f"https://hras.yseq.net/?dna_type=mt&hg={value}"),
            ("FTDNA mtDNA", f"https://discover.familytreedna.com/mtdna/{value}/tree"),
        ]
    return [
        ("YFull", f"https://www.yfull.com/tree/{value}/"),
        ("HRAS", f"https://hras.yseq.net/?dna_type=y&hg={value}"),
        ("FTDNA", f"https://discover.familytreedna.com/y-dna/{value}/tree"),
    ]
