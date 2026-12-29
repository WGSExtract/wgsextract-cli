import type { ResultWarningRecord } from "../../../../app/shared/generated/result-records.ts";
import type { Person } from "../../library.ts";
import { message } from "../../locale.ts";

/** Entry-local explanations supplied by the resolver; never guess mates here. */
function readChangeInstruction(diagnostic: Person["read_diagnostics"]): string {
  // The alignment-default control does not choose a PacBio read BAM.
  if (diagnostic?.pacbio_ambiguity || diagnostic?.selected.some((path) => /\.(?:ccs|subreads)\.bam$/i.test(path)))
    return "";
  return message("next.reads.change", { control: message("next.libraryMeta.setPrimary") });
}

function readSelectionMessages(diagnostic: Person["read_diagnostics"], includeChange = true): string[] {
  const notes: string[] = [];
  const change = includeChange ? readChangeInstruction(diagnostic) : "";
  if (!diagnostic) return notes;
  const files = diagnostic.selected.join(" + ");
  const alternatives =
    diagnostic.alternative_sets > 0
      ? message(diagnostic.alternative_sets === 1 ? "next.reads.otherOne" : "next.reads.otherMany", {
          count: diagnostic.alternative_sets,
        })
      : "";
  if (["complete_pair", "single_end"].includes(diagnostic.status)) {
    if (diagnostic.alternative_sets > 0) {
      const key =
        diagnostic.choice === "automatic"
          ? "next.reads.automatic"
          : diagnostic.choice === "saved"
            ? "next.reads.saved"
            : "next.reads.default";
      notes.push([message(key, { files }), alternatives, change].filter(Boolean).join(" "));
    }
  } else {
    const statuses: Record<string, string> = {
      ambiguous: "next.reads.ambiguous",
      missing_mate: "next.reads.incomplete",
      unavailable: "next.reads.unavailable",
      invalid: "next.reads.invalid",
    };
    const key = statuses[diagnostic.status];
    if (typeof key === "string")
      notes.push([message(key), files && `${files}.`, alternatives, change].filter(Boolean).join(" "));
  }
  if (diagnostic.warnings.includes("names_unverified")) notes.push(message("next.reads.names"));
  if (diagnostic.warnings.includes("identity_unverified")) notes.push(message("next.reads.identity"));
  return notes;
}

export function readDiagnostics(person: Person): string[] {
  const notes = readSelectionMessages(person.read_diagnostics, !person.read_defaults_unresolved);
  if (person.read_defaults_unresolved) {
    notes.unshift(
      [message("next.reads.unresolved"), readChangeInstruction(person.read_diagnostics)].filter(Boolean).join(" ")
    );
  }
  return notes;
}

/** Older or unrelated warnings retain their original message. */
export function readSelectionWarning(warning: Partial<ResultWarningRecord>): string | undefined {
  if (warning.code === "read_names_unverified") return message("next.reads.names");
  if (warning.code === "read_identity_unverified") return message("next.reads.identity");
  const details = warning.details;
  if (
    warning.code !== "read_selection" ||
    !details ||
    typeof details.read_status !== "string" ||
    typeof details.read_choice !== "string" ||
    typeof details.read_r1 !== "string" ||
    typeof details.read_r2 !== "string" ||
    typeof details.alternative_sets !== "number"
  )
    return warning.message;
  const notes = readSelectionMessages({
    status: details.read_status,
    choice: details.read_choice,
    selected: [details.read_r1, details.read_r2].filter(Boolean),
    alternative_sets: details.alternative_sets,
    warnings: [],
  });
  return notes.length ? notes.join(" ") : warning.message;
}
