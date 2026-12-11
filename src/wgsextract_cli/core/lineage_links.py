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


def _has_unsafe_code_points(value: str) -> bool:
    return any(
        ord(ch) <= 0x1F or ord(ch) == 0x7F or 0xD800 <= ord(ch) <= 0xDFFF
        for ch in value
    )


def sanitize_haplogroup_text(value: object) -> str:
    """Return a UTF-8-safe trimmed haplogroup label for display, or ``""`` if invalid."""
    if not isinstance(value, str) or _has_unsafe_code_points(value):
        return ""
    return value.strip()


def normalize_haplogroup(haplogroup: object) -> str:
    """Return the trimmed haplogroup/marker name, or ``""`` if empty, unknown, or unsafe."""
    cleaned = sanitize_haplogroup_text(haplogroup)
    if (
        not cleaned
        or len(cleaned) > _MAX_HAPLOGROUP_LENGTH
        or cleaned.casefold() in _UNKNOWN_HAPLOGROUPS
    ):
        return ""
    return cleaned


def link_target(
    haplogroup: object,
    *,
    marker: object = None,
    mitochondrial: bool = False,
) -> str:
    """Preferred normalized identifier for public tree and frequency links.

    For Y-DNA results, prefer the first valid terminal branch marker (e.g.
    ``M269`` from ``M269;PF6517;etc.``) over the long-form Yleaf haplogroup
    name, falling back to ``haplogroup``. Mitochondrial results always use
    ``haplogroup``.
    """
    if not mitochondrial and isinstance(marker, str):
        for part in marker.split(";"):
            cleaned = normalize_haplogroup(part)
            if cleaned and cleaned.casefold() != "etc.":
                return cleaned
    return normalize_haplogroup(haplogroup)


def tree_links(
    haplogroup: str, *, mitochondrial: bool = False
) -> list[tuple[str, str]]:
    """(label, URL) of the public resources showing ``haplogroup``; real endpoints
    only, containing only the URL-encoded haplogroup name. FamilyTreeDNA's mtDNA
    pages use Mitotree names, which match Haplogrep's ``mitotree-rcrs`` tree and
    often PhyloTree's."""
    cleaned = normalize_haplogroup(haplogroup)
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


def tree_links_for(
    tree_id: str, haplogroup: str, *, mitochondrial: bool = False
) -> list[tuple[str, str]]:
    """Public tree links matched to the specific calling tree ``tree_id``."""
    cleaned = normalize_haplogroup(haplogroup)
    if not cleaned:
        return []
    value = quote(cleaned, safe="")
    if mitochondrial:
        if tree_id == "mitotree-rcrs":
            return [
                (
                    "FTDNA mtDNA",
                    f"https://discover.familytreedna.com/mtdna/{value}/tree",
                ),
            ]
        return [
            ("YFull mtDNA", f"https://www.yfull.com/mtree/{value}/"),
            ("HRAS mtDNA", f"https://hras.yseq.net/?dna_type=mt&hg={value}"),
        ]
    if tree_id == "ftdna":
        return [
            ("FTDNA", f"https://discover.familytreedna.com/y-dna/{value}/tree"),
        ]
    if tree_id == "isogg":
        return [
            ("HRAS", f"https://hras.yseq.net/?dna_type=y&hg={value}"),
        ]
    if tree_id == "yfull":
        return [
            ("YFull", f"https://www.yfull.com/tree/{value}/"),
            ("HRAS", f"https://hras.yseq.net/?dna_type=y&hg={value}"),
        ]
    return tree_links(cleaned, mitochondrial=False)
