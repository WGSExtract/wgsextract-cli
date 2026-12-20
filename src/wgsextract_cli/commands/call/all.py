"""``call all``: call several variant types in one run, optionally merged."""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import Any

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.api._specs.call_variants import (
    CallAllParams,
    CallCnvParams,
    CallSvParams,
    VcfIndelParams,
    VcfSnpParams,
    call_types,
)
from wgsextract_cli.commands.call.bcftools import run_small_variants
from wgsextract_cli.commands.call.setup import record_variants
from wgsextract_cli.commands.call.structural import _cnv_caller as cnv_caller
from wgsextract_cli.commands.call.structural import _sv_caller as sv_caller
from wgsextract_cli.commands.call.structural import (
    mixed_call_region,
    run_cnv,
    run_sv,
    validate_pbsv_region,
)
from wgsextract_cli.commands.vcf._naming import vcf_output_name
from wgsextract_cli.commands.vcf.merge import merge_vcfs
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import WGSExtractError

#: The output role of each type's VCF, as its own command records it.
TYPE_ROLES = {
    "snp": "snps",
    "indel": "indels",
    "sv": "structural_variants",
    "cnv": "copy_number_variants",
}
MERGED_NAME = "variants.vcf.gz"
MERGED_GVCF_NAME = "variants.g.vcf.gz"


def _step_params(
    params: CallAllParams, kind: str, *, gvcf: bool = False
) -> VcfSnpParams | VcfIndelParams | CallSvParams | CallCnvParams:
    """The params of one type's own command. Settings ``call all`` doesn't
    take (mimalloc, parallel) come from config.toml, as they would there; the
    ones it passes on are already resolved, so config doesn't override them."""
    common: dict[str, Any] = {
        "input": params.input,
        "ref": params.ref,
        "outdir": params.outdir,
        "threads": params.threads,
        "region": params.region,
        "qc_min_depth": params.qc_min_depth,
    }
    step: VcfSnpParams | VcfIndelParams | CallSvParams | CallCnvParams
    if kind in ("snp", "indel"):
        cls = VcfSnpParams if kind == "snp" else VcfIndelParams
        common["ploidy"] = params.ploidy
        common["reference_evidence"] = "gvcf" if gvcf else "none"
        step = cls(**common)
    elif kind == "sv":
        common.update(
            caller=params.sv_caller,
            pacbio=params.pacbio,
            ont=params.ont,
            long_read=params.long_read,
            ccs=params.ccs,
            tandem_repeats=params.tandem_repeats,
        )
        step = CallSvParams(**common)
    else:
        common.update(
            caller=params.cnv_caller,
            pacbio=params.pacbio,
            ont=params.ont,
            long_read=params.long_read,
            ploidy=params.cnv_ploidy,
        )
        step = CallCnvParams(**common)
    return with_config_defaults(step, keep=common)


def _run_step(
    params: CallAllParams,
    kind: str,
    *,
    gvcf: bool,
    variants: bool = True,
    multi_pass: bool = False,
) -> None:
    """Run one type as its own command would."""
    step = _step_params(params, kind, gvcf=gvcf)
    if isinstance(step, VcfSnpParams | VcfIndelParams):
        run_small_variants(step, variants=variants, multi_pass=multi_pass)
    elif isinstance(step, CallSvParams):
        run_sv(step)
    else:
        run_cnv(step)


def _preflight(params: CallAllParams, types: list[str]) -> list[str]:
    """Refuse SV and CNV calling that can't run before any type is called,
    so a missing caller or a bad SV flag doesn't surface hours in. Returns
    the SV and CNV callers the run uses."""
    callers: list[str] = []
    extra_tools: list[str] = []
    if "sv" in types:
        sv = _step_params(params, "sv")
        assert isinstance(sv, CallSvParams)
        caller, _reason, _hifi = sv_caller(sv)
        if caller == "pbsv":
            validate_pbsv_region(sv.region)
        callers.append(caller)
    if "cnv" in types:
        cnv = _step_params(params, "cnv")
        assert isinstance(cnv, CallCnvParams)
        caller, _reason = cnv_caller(cnv)
        callers.append(caller)
        if caller == "spectre":
            extra_tools.append("mosdepth")
    if callers:
        verify_dependencies(
            [*dict.fromkeys([*callers, *extra_tools]), "bcftools", "tabix", "samtools"]
        )
    return list(dict.fromkeys(callers))


def _merged_name(
    input_path: str | Path,
    types: list[str],
    gvcf: bool,
    callers: list[str],
) -> str:
    """The merged file's name: ``<base>_<types>[.<caller>][.g].vcf.gz``."""
    non_default = [c for c in callers if c != "delly"]
    caller = (
        ".".join(non_default)
        if non_default and not any(t in ("snp", "indel") for t in types)
        else None
    )
    return vcf_output_name(input_path, types, gvcf=gvcf, caller=caller)


def _output_for(role: str) -> str:
    for record in reversed(current_result().outputs):
        if record.role == role:
            return record.path
    raise WGSExtractError(f"The {role.replace('_', ' ')} step wrote no VCF.")


def run_call(params: CallAllParams) -> None:
    """``call all``: each chosen type as its own command would, then the merge.

    With the gVCF, one bcftools pass writes it in place of the SNP and indel
    VCFs, since it holds both. With ``merge`` the parts are removed once
    they are joined, leaving the merged file."""
    types = call_types(params.types)
    callers = _preflight(params, types)
    small = [kind for kind in types if kind in ("snp", "indel")]
    small_params = params
    if small and params.region is not None and ("sv" in types or "cnv" in types):
        small_params = dataclasses.replace(
            params,
            region=mixed_call_region(
                str(params.input),
                str(params.ref) if params.ref else None,
                params.region,
            ),
        )
    gvcf = params.reference_evidence == "gvcf"
    parts: list[str] = []
    if small and gvcf:
        logging.info("call all: writing the SNP and indel gVCF")
        _run_step(small_params, small[0], gvcf=True, variants=False)
        parts.append(_output_for("reference_evidence"))
    for kind in types:
        if kind in small and gvcf:
            continue
        logging.info(f"call all: calling {kind}")
        _run_step(
            small_params if kind in small else params,
            kind,
            gvcf=False,
            multi_pass=len(small) > 1,
        )
        parts.append(_output_for(TYPE_ROLES[kind]))
    # Each step set the run's variant count to its own; the run's is their sum,
    # unknown when a count is: the gVCF, whose records include reference
    # blocks, has none, so with it the SNP and indel counts are unknown.
    counts = [_variant_count(TYPE_ROLES[kind]) for kind in types]
    known = [count for count in counts if count is not None]
    total = sum(known) if len(known) == len(counts) else None
    current_result().add_metrics(types=",".join(types), variants=total)
    if params.merge and parts:
        outdir = params.outdir or Path(params.input).absolute().parent
        name = _merged_name(params.input, types, gvcf, callers)
        out_vcf = str(Path(outdir, name))
        resolved_out = Path(out_vcf).resolve()
        if len(parts) == 1 and Path(parts[0]).resolve() == resolved_out:
            logging.info(f"call all: {out_vcf} already holds all requested variants")
            result = current_result()
            for p in (parts[0], parts[0] + ".tbi", parts[0] + ".csi"):
                result.discard_output(p)
        else:
            logging.info(f"call all: merging {len(parts)} VCFs into {out_vcf}")
            merge_vcfs(parts, out_vcf)
            _remove_parts([p for p in parts if Path(p).resolve() != resolved_out])
        record_variants(out_vcf, "merged_variants", None if small and gvcf else total)
        # The merge is made from the parts (which the manifest keeps as
        # discarded temporary files rather than deliverables), called from
        # the reads.
        current_result().add_output(
            out_vcf, "merged_variants", sources=[*parts, params.input]
        )


def _variant_count(role: str) -> int | None:
    for record in current_result().outputs:
        if record.role == role:
            count = record.metrics.get("variants")
            return count if isinstance(count, int) else None
    return None


def _remove_parts(parts: list[str]) -> None:
    """Delete the merged parts and their indexes; the result keeps them as
    discarded temporary files, not outputs."""
    result = current_result()
    for part in parts:
        for path in (part, part + ".tbi", part + ".csi"):
            result.discard_output(path)
            Path(path).unlink(missing_ok=True)


cmd_call = cli_handler(CallAllParams, run_call)
