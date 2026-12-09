"""Offline disclosures for analysis retries with a bounded public-data scope."""

from pathlib import Path

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams
from wgsextract_cli.api._specs.health import HealthPgsParams


def can_review(op: str, values: dict[str, object]) -> bool:
    if op == "ancestry/admixture":
        return True
    return op == "health/pgs" and bool(
        values.get("build") == "GRCh38"
        or (
            not values.get("scoring_file")
            and any(values.get(key) for key in ("pgs_id", "pgs_ids", "trait"))
        )
    )


def analysis_files(params: Params) -> list[tuple[str, Path]]:
    if isinstance(params, AncestryAdmixtureParams):
        from wgsextract_cli.core import ancestry_reference

        params = with_config_defaults(params)
        library = ancestry_reference.library_for(
            str(params.ref) if params.ref else None
        )
        files = [
            (ancestry_reference.URL, ancestry_reference.path(library)),
            (ancestry_reference.REGIONS_URL, ancestry_reference.regions_path(library)),
        ]
        if params.paint:
            files += [
                (
                    ancestry_reference.PAINTING_REGIONS_URL,
                    ancestry_reference.painting_regions_path(library),
                ),
                (
                    ancestry_reference.PAINTING_URL,
                    ancestry_reference.painting_path(library),
                ),
            ]
        return files
    if not isinstance(params, HealthPgsParams):
        return []
    from wgsextract_cli.core import ancestry_reference, pgs, pgs_reference

    params = with_config_defaults(params)
    files = []
    if not params.scoring_file:
        selected = params.pgs_id or pgs.CURATED.get(params.trait or "")
        ids = params.pgs_ids or ((selected,) if selected else ())
        if not ids:
            return []
        folder = (params.outdir or params.input.parent) / "pgs_catalog"
        for id in ids:
            files.extend(
                [
                    (f"{pgs.CATALOG_ORIGIN}/rest/score/{id}/", folder / f"{id}.json"),
                    # The Catalog supplies the actual weights filename at run time.
                    (
                        f"{pgs.WEIGHTS_ROOT}/{id}/",
                        folder / f"{id}_{params.build}.txt.gz",
                    ),
                ]
            )
    if params.build == pgs_reference.BUILD:
        ref = str(params.ref) if params.ref else None
        files.extend(
            [
                (pgs_reference.URL, pgs_reference.path(pgs_reference.library_for(ref))),
                (
                    ancestry_reference.URL,
                    ancestry_reference.path(ancestry_reference.library_for(ref)),
                ),
            ]
        )
    return files
