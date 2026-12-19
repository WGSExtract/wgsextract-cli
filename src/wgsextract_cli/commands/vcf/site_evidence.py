"""Write offline site evidence and its standard result manifest."""

from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api.vcf_specs.site_evidence import VcfSiteEvidenceParams
from wgsextract_cli.core import reference_evidence as evidence
from wgsextract_cli.core.alignment_evidence import AlignmentReads
from wgsextract_cli.core.config import output_directory
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.lookup import genotypes
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.site_evidence import POLICY, collect, empty_row, read_sites
from wgsextract_cli.core.table_writer import Column, write_table
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.core.variant_confidence import thresholds_from


def run_site_evidence(params: VcfSiteEvidenceParams) -> None:
    verify_dependencies(["samtools"] if params.alignment else ["bcftools"])
    sites = read_sites(params.sites)
    result = current_result()
    result.add_input(params.sites, "sites")
    primary = params.alignment or params.gvcf
    assert primary is not None
    outdir = Path(params.outdir or output_directory([primary]) or primary.parent)
    outdir.mkdir(parents=True, exist_ok=True)
    with scratch_directory(outdir, ".site_evidence_") as work:
        if params.alignment:
            alignment = AlignmentReads.checked(
                params.alignment, params.alignment_reference, params.sample
            )
            rows = collect(alignment, sites, Path(work))
            for path, role in (
                (alignment.path, "alignment"),
                (alignment.index, "alignment_index"),
                (alignment.reference, "alignment_reference"),
                (alignment.reference + ".fai", "reference_index"),
            ):
                result.add_input(path, role)
            result.add_metrics(sample=alignment.sample, reference_build=alignment.build)
            result.set_details({"site_evidence_policy": POLICY})
        else:
            assert params.gvcf is not None
            source = genotypes.open_vcf(
                str(params.gvcf), params.sample, option="--gvcf"
            )
            if not source.is_gvcf or not source.indexed:
                raise UsageError(
                    "--gvcf requires an indexed gVCF with reference evidence."
                )
            reader = evidence.ReferenceEvidence(
                source.path,
                header_text=source.header,
                check_variant_quality=True,
                required_reference_ploidy=2,
            )
            states = dict(
                evidence.site_states(
                    reader,
                    ((s.chrom, s.pos, s.pos) for s in sites),
                    thresholds_from(params),
                )
            )
            rows = []
            for site in sites:
                row = empty_row(site, "unsupported_allele")
                row["source"] = "gvcf"
                if site.supported:
                    state = states[site.chrom, site.pos, site.pos]
                    row["reason"] = state.value
                    if state is evidence.State.CALLABLE_REFERENCE:
                        row.update(state="reference_supported", callable=True)
                rows.append(row)
            result.add_input(params.gvcf, "gvcf")
            result.add_metrics(sample=source.sample)
            result.set_details(
                {
                    "site_evidence_policy": "gVCF caller reference evidence; unavailable read counts are null"
                }
            )
        output = outdir / "site_evidence.tsv"
        if any(
            output.resolve() == Path(record.path).resolve() for record in result.inputs
        ):
            raise UsageError("Site evidence output would overwrite an input.")
        columns = tuple(
            Column(
                name,
                "INTEGER"
                if name in ("pos", "depth", "ref_count", "alt_count", "callable")
                or name.endswith(("_forward", "_reverse"))
                else "REAL"
                if name.endswith("_fraction")
                else "TEXT",
            )
            for name in rows[0]
        )
        count = write_table(
            output, columns, ([row[c.name] for c in columns] for row in rows), "tsv"
        )
    result.add_output(output, "site_evidence", metrics={"rows": count})
    result.add_metrics(rows=count)
    human_output(f"Read evidence, not genotypes: {output}")


cmd_site_evidence = cli_handler(VcfSiteEvidenceParams, run_site_evidence)
