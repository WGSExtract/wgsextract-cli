from wgsextract_cli.core.lineage_links import (
    tree_links as tree_links,
)
from wgsextract_cli.core.lineage_links import (
    tree_links_for,
)
from wgsextract_cli.core.results import human_output


def print_tree_links(
    haplogroup: str, *, mitochondrial: bool = False, tree_id: str | None = None
) -> None:
    if tree_id and (
        tree_id.strip().lower() == "theytree"
        or tree_id.strip().lower().startswith("theytree-")
    ):
        links = tree_links_for(tree_id, haplogroup, mitochondrial=mitochondrial)
    else:
        links = tree_links(haplogroup, mitochondrial=mitochondrial)
    for label, url in links:
        human_output(f"{label}: {url}")
