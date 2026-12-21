import { parseRoute } from "../router.ts";

/** Only route structure belongs in the editable context line; never identifiers or query values. */
export function reportRoutePattern(route: string): string {
  const path = route.split(/[?#]/, 1)[0] ?? "";
  const parsed = parseRoute(path);
  let pattern: string;
  if (parsed.isLibrary) pattern = "";
  else if (parsed.personSlug) pattern = "people/<person>";
  else if (parsed.fileRoute) pattern = parsed.fileRoute.personSlug ? "people/<person>/files/<file>" : "files/<file>";
  else if (parsed.assignFileSlug) pattern = "add/file/<file>";
  else if (parsed.isAdding) pattern = parsed.addPersonSlug ? "add/<person>" : path === "add/file" ? "add/file" : "add";
  else if (parsed.tasks) pattern = parsed.tasks.personSlug ? "tasks/<person>" : "tasks";
  else if (parsed.task)
    pattern = "task/<task>" + (parsed.task.personSlug ? "/<person>" : "") + (parsed.task.fileSlug ? "/<file>" : "");
  else if (parsed.gene)
    pattern = "gene" + (parsed.gene.personSlug ? "/<person>" : "") + (parsed.gene.fileSlug ? "/<file>" : "");
  else if (parsed.jobSlug) pattern = "jobs/<job>";
  else if (
    [
      "jobs",
      "states",
      "viewer",
      "setup",
      "settings",
      "settings/network",
      "report-issue",
      "programs",
      "references/genomes",
      "references/data",
      "references/examples",
      "learn",
    ].includes(path)
  )
    pattern = path;
  else if (/^learn\/[^/]+(?:\/[^/]+)?$/.test(path))
    pattern = path.split("/").length === 3 ? "learn/<lesson>/<section>" : "learn/<lesson>";
  else pattern = "<unknown>";
  return `/next${pattern ? `/${pattern}` : ""}`;
}
