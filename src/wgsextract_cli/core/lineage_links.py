"""Public haplogroup tree and frequency-map links."""

from collections.abc import Mapping, Sequence
from urllib.parse import quote

from wgsextract_cli.policy import LineageLinkTemplate, load_default_policy

_LINEAGE_POLICY = load_default_policy().network_links.lineage_links

_UNKNOWN_HAPLOGROUPS = frozenset(
    item.casefold() for item in _LINEAGE_POLICY.unknown_haplogroups
)
_MAX_HAPLOGROUP_LENGTH = _LINEAGE_POLICY.max_haplogroup_length
_Y_TEMPLATES: Mapping[str, LineageLinkTemplate] = {
    tpl.id: tpl for tpl in _LINEAGE_POLICY.y_templates
}
_MT_TEMPLATES: Mapping[str, LineageLinkTemplate] = {
    tpl.id: tpl for tpl in _LINEAGE_POLICY.mt_templates
}
_Y_TREE_LINK_IDS = _LINEAGE_POLICY.tree_link_ids_y
_MT_TREE_LINK_IDS = _LINEAGE_POLICY.tree_link_ids_mt


def phylotree_subtree_page(haplogroup: str) -> str:
    """Map an mtDNA haplogroup to its PhyloTree Build 17 subtree page stem.

    For example, ``H1a`` / ``HV0`` / ``V`` / ``R0a`` map to ``R0``
    (``https://www.phylotree.org/tree/R0.htm``), ``K1a`` maps to ``U``,
    and ``J1c`` / ``T2b`` map to ``JT``.
    """
    hg = haplogroup.strip().upper()
    if not hg:
        return "index"
    for prefix, page in (
        ("L0", "L0"),
        ("L1", "L1"),
        ("L2", "L2"),
        ("L3", "L3"),
        ("L4", "L4"),
        ("L5", "L5"),
        ("L6", "L6"),
        ("M7", "M7"),
        ("M8", "M8"),
        ("M9", "M9"),
        ("N1", "N1"),
        ("N2", "N2"),
        ("N9", "N9"),
        ("R0", "R0"),
        ("R9", "R9"),
        ("HV", "R0"),
        ("JT", "JT"),
        ("CZ", "M8"),
    ):
        if hg.startswith(prefix):
            if (
                prefix[-1].isdigit()
                and len(hg) > len(prefix)
                and hg[len(prefix)].isdigit()
            ):
                continue
            return page
    lead = hg[0]
    if lead in ("H", "V"):
        return "R0"
    if lead in ("J", "T"):
        return "JT"
    if lead in ("U", "K"):
        return "U"
    if lead in ("C", "Z"):
        return "M8"
    if lead == "E":
        return "M9"
    if lead == "I":
        return "N1"
    if lead == "W":
        return "N2"
    if lead == "Y":
        return "N9"
    if lead == "F":
        return "R9"
    if lead in ("M", "Q"):
        return "M"
    if lead in ("N", "O", "S"):
        return "N"
    if lead in ("R", "P"):
        return "R"
    if lead in ("A", "B", "D", "G", "X"):
        return lead
    return "index"


def _render_links(
    ids: Sequence[str],
    templates: Mapping[str, LineageLinkTemplate],
    encoded_haplogroup: str,
    raw_haplogroup: str = "",
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for link_id in ids:
        if link_id not in templates:
            continue
        target = (
            phylotree_subtree_page(raw_haplogroup or encoded_haplogroup)
            if link_id == "phylotree"
            else encoded_haplogroup
        )
        out.append(
            (
                templates[link_id].label,
                templates[link_id].url_template.replace("{haplogroup}", target),
            )
        )
    return out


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


def _is_theytree_id(tree_id: str | None) -> bool:
    if not tree_id:
        return False
    lowered = tree_id.strip().lower()
    return lowered == "theytree" or lowered.startswith("theytree-")


def link_target(
    haplogroup: object,
    *,
    marker: object = None,
    mitochondrial: bool = False,
    tree_id: str | None = None,
) -> str:
    """Preferred normalized identifier for public tree and frequency links.

    For Y-DNA results on YFull/FTDNA/ISOGG, prefer the first valid terminal
    branch marker (e.g. ``M269`` from ``M269;PF6517;etc.``) over the long-form
    Yleaf haplogroup name, falling back to ``haplogroup``. TheYtree Y links
    resolve canonical clade node names (e.g. ``R-M269``, ``O-M122``, ``O``)
    rather than bare SNPs, stripping any ``*(x...)`` paragroup suffix.
    Mitochondrial results always use ``haplogroup``.
    """
    if not mitochondrial and _is_theytree_id(tree_id):
        cleaned_hg = sanitize_haplogroup_text(haplogroup)
        if cleaned_hg:
            return normalize_haplogroup(cleaned_hg.split("*", 1)[0])
        return ""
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
        return _render_links(
            _MT_TREE_LINK_IDS["default"], _MT_TEMPLATES, value, cleaned
        )
    return _render_links(_Y_TREE_LINK_IDS["default"], _Y_TEMPLATES, value, cleaned)


def tree_links_for(
    tree_id: str, haplogroup: str, *, mitochondrial: bool = False
) -> list[tuple[str, str]]:
    """Public tree links matched to the specific calling tree ``tree_id``."""
    cleaned = normalize_haplogroup(haplogroup)
    if not cleaned:
        return []
    value = quote(cleaned, safe="")
    policy_key = "theytree" if _is_theytree_id(tree_id) else tree_id
    if mitochondrial:
        ids = _MT_TREE_LINK_IDS.get(policy_key)
        if ids is None:
            ids = _MT_TREE_LINK_IDS.get("phylotree", _MT_TREE_LINK_IDS["default"])
        return _render_links(ids, _MT_TEMPLATES, value, cleaned)
    ids = _Y_TREE_LINK_IDS.get(policy_key, _Y_TREE_LINK_IDS["default"])
    return _render_links(ids, _Y_TEMPLATES, value, cleaned)


def candidate_link_target(candidate: Mapping[str, object], *, tree_id: str) -> str:
    """Clade Finder links use the first derived marker on the terminal branch."""
    markers = candidate.get("derived_markers")
    marker = markers[0] if isinstance(markers, list) and markers else None
    return link_target(candidate.get("haplogroup"), marker=marker, tree_id=tree_id)
