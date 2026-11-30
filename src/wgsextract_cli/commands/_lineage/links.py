from wgsextract_cli.core.lineage_links import tree_links as tree_links
from wgsextract_cli.core.results import human_output


def print_tree_links(haplogroup: str, *, mitochondrial: bool = False) -> None:
    for label, url in tree_links(haplogroup, mitochondrial=mitochondrial):
        human_output(f"{label}: {url}")
