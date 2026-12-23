import type { FailureAdvice } from "../../../app/shared/generated/server-transport.ts";
import { onlineOnlyPolicy, yDnaSexGatePolicy } from "../../../app/shared/policy.ts";
import { formatList, message } from "../locale.ts";
import type { Diagnostic } from "../tools/api.ts";

const onlineOnly = onlineOnlyPolicy();
const ySexGate = yDnaSexGatePolicy();

export type { FailureAdvice };

const reasons: Partial<Record<string, FailureAdvice["reason"]>> = {
  missing_dependency: "missing_tool",
  tool_missing: "missing_tool",
  reference_missing: "reference_missing",
  [onlineOnly.reference_unconfirmed_code]: "reference_missing",
  reference_metadata_unavailable: "reference_missing",
  reference_mismatch: "reference_mismatch",
  input_unavailable: "input_unreadable",
  fastq_input_missing: "input_unreadable",
  missing_input: "input_unreadable",
  alignment_quickcheck_failed: "input_unreadable",
  roh_input_unreadable: "input_unreadable",
  [ySexGate.block_code]: "no_y_markers",
  disk_full: "disk_full",
  output_disk_full: "disk_full",
  public_data_missing: "public_data",
  analysis_data_missing: "public_data",
  network_off: "offline",
  network_disabled: "offline",
  job_network_disabled: "offline",
  download_network_blocked: "offline",
};

export function diagnosticAdvice(diagnostic?: Partial<Diagnostic>, advice?: FailureAdvice) {
  if (
    diagnostic?.message ===
    "This file or its sorted copy is larger than 3 MiB. The sorted copy can't be checked for changes, so it isn't counted as covering this file."
  ) {
    return { title: message("next.jobs.failure.sortedCopyTooLarge") };
  }
  const code = diagnostic?.code;
  if (code === "setup_required") {
    return { title: message("app.nextSetup.failed"), href: "/next/setup", label: message("next.settings.setupLink") };
  }
  if (code === "estimated_disk_shortfall") {
    return { title: message("next.jobs.failure.diskEstimate"), help: message("next.jobs.failure.diskHelp") };
  }
  if (code === "path_not_allowed" || code === "index_destination_unavailable") {
    if (code === "path_not_allowed" && diagnostic?.field === "outdir" && diagnostic.path) {
      return {
        title: message("next.jobs.labFolderNotAllowed", { folder: diagnostic.path }),
        help: message("next.jobs.failure.allowOrChooseOutputFolder"),
        href: "/next/settings",
        label: message("next.jobs.openSettings"),
      };
    }
    return {
      title: message("next.jobs.failure.destination"),
      href: "/next/settings",
      label: message("next.jobs.failure.allowedFolders"),
    };
  }
  if (code === "output_not_writable") {
    return {
      title: diagnostic?.path
        ? message("next.jobs.labFolderNotWritable", { folder: diagnostic.path })
        : message("next.jobs.failure.outputNotWritable"),
      help: message("next.jobs.failure.chooseOutputFolder"),
      href: "/next/settings",
      label: message("next.jobs.openSettings"),
    };
  }
  if (code === "workspace_busy") {
    return { title: message("next.shell.indexWorkspaceBusy") };
  }
  if (code === "output_exists" || code === "fastq_output_conflict") {
    return { title: message("next.jobs.failure.outputExists") };
  }
  if (code === "assembly_mismatch" && !advice && !diagnostic?.repair) {
    return { title: message("next.jobs.failure.assemblyMismatch") };
  }
  if (code === "index_missing" || code === "index_stale" || code === "index_mismatch") {
    return {
      title: message(code === "index_missing" ? "next.jobs.failure.indexMissing" : "next.jobs.failure.indexInvalid"),
    };
  }
  if (code === "alignment_not_coordinate_sorted") {
    return { title: message("next.jobs.failure.sort") };
  }
  if (code === "variant_not_indexable" && diagnostic?.repair) {
    return {
      title: message(diagnostic.repair.op === "vcf/sort" ? "next.jobs.failure.sortVcf" : "next.jobs.failure.compress"),
    };
  }
  if (code === "variant_truncated" || code === "variant_eof_missing") {
    return {
      title: message("next.jobs.failure.variantDamaged"),
      help: message("next.jobs.failure.variantDamagedHelp"),
    };
  }
  if (code === "use_type_disallowed") {
    return {
      title: diagnostic?.message || message("next.jobs.failure.useTypeDisallowed"),
      help: message("next.jobs.failure.useTypeHelp"),
      href: "/next/settings",
      label: message("next.policy.changeUseType"),
    };
  }
  if (code === "vep_cache_missing") {
    return {
      title: message("next.jobs.failure.referenceMissing"),
      help: message("next.jobs.failure.referenceHelp"),
      href: "/next/references/data",
      label: message("next.settings.reviewReferences"),
    };
  }
  const reason =
    code === "assembly_mismatch"
      ? "reference_mismatch"
      : code && Object.hasOwn(reasons, code)
        ? reasons[code]
        : undefined;
  return explainFailure(
    advice ?? (reason ? { reason, tools: diagnostic?.tool ? [diagnostic.tool] : undefined } : undefined)
  );
}

export function plainFailure(diagnostic?: Partial<Diagnostic>, advice?: FailureAdvice, fallback = "") {
  return (
    diagnosticAdvice(diagnostic, advice)?.title ??
    (diagnostic?.message && !/\b(?:rerun|run|try)\s+['"`]?wgsextract\b/i.test(diagnostic.message)
      ? diagnostic.message
      : fallback)
  );
}

export function explainFailure(advice?: FailureAdvice) {
  switch (advice?.reason) {
    case "missing_tool":
      return {
        title: advice.tools?.length
          ? message("next.jobs.failure.toolsNamed", { tools: formatList(advice.tools) })
          : message("next.jobs.failure.tools"),
        help: message("next.jobs.failure.toolsHelp"),
        href: "/next/programs",
        label: message("next.jobs.failure.analysisTools"),
      };
    case "reference_missing":
    case "reference_mismatch":
      return {
        title: message(
          advice.reason === "reference_missing"
            ? "next.jobs.failure.referenceMissing"
            : "next.jobs.failure.referenceMismatch"
        ),
        help: message("next.jobs.failure.referenceHelp"),
        href: "/next/references/genomes",
        label: message("next.settings.reviewReferences"),
      };
    case "input_unreadable":
      return {
        title: message("next.jobs.failure.input"),
        help: message("next.jobs.failure.inputHelp"),
        href: "/next/",
        label: message("next.jobs.failure.openLibrary"),
      };
    case "no_y_markers":
      return { title: message("next.jobs.failure.noY"), help: message("next.jobs.failure.noYHelp") };
    case "disk_full":
      return { title: message("next.jobs.failure.disk"), help: message("next.jobs.failure.diskHelp") };
    case "memory":
      return { title: message("next.jobs.failure.memory"), help: message("next.jobs.failure.memoryHelp") };
    case "killed":
      return { title: message("next.jobs.failure.killed"), help: message("next.jobs.failure.killedHelp") };
    case "interrupted":
      return { title: message("next.jobs.failure.interrupted"), help: message("next.jobs.failure.interruptedHelp") };
    case "public_data":
      return {
        title: message("next.jobs.failure.publicData"),
        help: message("next.jobs.failure.publicDataHelp"),
      };
    case "offline":
      return {
        title: message("next.jobs.failure.offline"),
        help: message("next.jobs.failure.offlineHelp"),
        href: "/next/settings/network",
        label: message("next.settings.networkSettings"),
      };
  }
}
