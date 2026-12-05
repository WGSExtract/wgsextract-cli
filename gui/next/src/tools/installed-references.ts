import { readReferences } from "../references/api.ts";
import { message } from "../locale.ts";

export async function installedReferences(signal: AbortSignal) {
  const { status, listing } = await readReferences(signal);
  const catalog = new Map(listing.genomes.map((item) => [item.file, item]));
  return status.genomes.flatMap((item) => {
    const path = "path" in item && typeof item.path === "string" ? item.path : undefined;
    const build = catalog.get(item.name)?.build;
    const name = [item.name, build].filter(Boolean).join(" · ");
    return path ? [{ path, label: item.configured ? message("next.recipe.defaultReference", { name }) : name }] : [];
  });
}
