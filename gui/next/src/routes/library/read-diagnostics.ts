import type { Person } from "../../library.ts";
import { message } from "../../locale.ts";

/** Entry-local explanations supplied by the resolver; never guess mates here. */
export function readDiagnostics(person: Person): string[] {
  const notes: string[] = [];
  const change = message("next.reads.change", { control: message("next.libraryMeta.setPrimary") });
  if (person.read_defaults_unresolved) notes.push(`${message("next.reads.unresolved")} ${change}`);
  const diagnostic = person.read_diagnostics;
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
      notes.push(`${message(key, { files })} ${alternatives} ${change}`);
    }
  } else {
    const statuses: Record<string, string> = {
      ambiguous: "next.reads.ambiguous",
      missing_mate: "next.reads.incomplete",
      unavailable: "next.reads.unavailable",
      invalid: "next.reads.invalid",
    };
    const key = statuses[diagnostic.status];
    if (key) notes.push([message(key), files && `${files}.`, alternatives, change].filter(Boolean).join(" "));
  }
  if (diagnostic.warnings.includes("names_unverified")) notes.push(message("next.reads.names"));
  if (diagnostic.warnings.includes("identity_unverified")) notes.push(message("next.reads.identity"));
  return notes;
}
