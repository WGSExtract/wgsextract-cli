import logging
import tempfile
from pathlib import Path

from wgsextract_cli.api._specs.call_variants import VcfFreebayesParams
from wgsextract_cli.commands.call.setup import (
    plain_reference,
    record_variants,
    setup_caller,
)
from wgsextract_cli.core import ultima
from wgsextract_cli.core.command_messages.vcf import LOG_MESSAGES
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.output_checks import warn_if_no_variants
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.region_selection import (
    selected_intervals,
    write_bed_intervals,
)
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    UsageError,
)
from wgsextract_cli.core.vcf_output import publish_called_vcf


def write_region_bed(region: str, lengths: dict[str, int], bed: str) -> None:
    """Write 1-based inclusive regions as 0-based half-open BED intervals."""
    try:
        intervals = selected_intervals(region, lengths, commas=True)
    except (OSError, ValueError) as error:
        raise UsageError(f"Invalid --region: {error}") from error
    write_bed_intervals(Path(bed), intervals)


def run_freebayes(params: VcfFreebayesParams) -> None:
    """``call small --caller freebayes``: FreeBayes into ``freebayes.vcf.gz``."""
    verify_dependencies(["freebayes", "bcftools", "bgzip", "tabix", "samtools"])
    setup = setup_caller(params)
    outdir, ref = setup.outdir, setup.ref
    input_file, region = str(params.input), params.region
    if ultima.alignment_is_ultima(input_file):
        ultima.warn_no_flow_model("FreeBayes")

    from wgsextract_cli.commands.vcf._naming import vcf_output_name

    out_vcf = str(
        Path(outdir, vcf_output_name(input_file, ("snp", "indel"), caller="freebayes"))
    )
    logging.info(LOG_MESSAGES["vcf_calling_freebayes"].format(output=out_vcf))

    # FreeBayes needs an uncompressed reference.
    with (
        plain_reference(ref, outdir) as use_ref,
        tempfile.TemporaryDirectory(
            dir=scratch_parent(outdir), prefix=".wgse_fb_"
        ) as work,
    ):
        # Regions as a BED: freebayes reads -r as 0-based (so chr1:1000-1050
        # lost position 1000).
        bed = None
        if region:
            bed = str(Path(work, "regions.bed"))
            write_region_bed(region, read_fai_lengths(use_ref), bed)
        if input_file.lower().endswith(".cram"):
            # Decode CRAM with samtools and stream uncompressed BAM to freebayes.
            # It can't seek in a stream, so its calls are cut to the region
            # afterwards: the streamed reads overlap the region's edges.
            view_cmd = ["samtools", "view", "-u", "-h", "-T", use_ref]
            if bed:
                view_cmd += ["-M", "-L", bed]
            view_cmd += ["--", input_file]
            stages = [view_cmd, ["freebayes", "-f", use_ref, "--stdin"]]
            keep = ["-T", bed] if bed else []
        else:
            targets = ["--targets", bed] if bed else []
            stages = [["freebayes", "-f", use_ref, *targets, input_file]]
            keep = []
        stages.append(["bcftools", "view", *keep, "-Ov"])
        publish_called_vcf(out_vcf, stages=stages)
    record_variants(out_vcf, "variants", warn_if_no_variants(out_vcf, ref, region))
