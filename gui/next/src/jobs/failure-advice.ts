import { formatList, message } from "../locale.ts";

export type FailureAdvice = {
  reason:
    | "missing_tool"
    | "reference_missing"
    | "reference_mismatch"
    | "input_unreadable"
    | "no_y_markers"
    | "disk_full"
    | "memory"
    | "killed"
    | "interrupted"
    | "public_data"
    | "offline";
  tools?: string[];
};

export function explainFailure(advice?: FailureAdvice) {
  switch (advice?.reason) {
    case "missing_tool":
      return {
        title: advice.tools?.length
          ? message("next.jobs.failure.toolsNamed", { tools: formatList(advice.tools) })
          : message("next.jobs.failure.tools"),
        help: message("next.jobs.failure.toolsHelp"),
        href: "#settings/tools",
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
        href: "#references",
        label: message("next.settings.reviewReferences"),
      };
    case "input_unreadable":
      return {
        title: message("next.jobs.failure.input"),
        help: message("next.jobs.failure.inputHelp"),
        href: "#library",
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
      return { title: message("next.jobs.failure.offline"), help: message("next.jobs.failure.offlineHelp") };
  }
}
