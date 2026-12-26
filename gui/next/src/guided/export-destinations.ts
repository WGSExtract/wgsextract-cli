import { message } from "../locale.ts";
import type { SavedOutput } from "../jobs/api.ts";

type Destination = { name: string; format: string; steps?: string[] };

const gedmatch = (): Destination => ({ name: "GEDmatch", format: message("next.jobs.exports.forGedmatch") });
const myHeritage = () => ({
  name: message("next.jobs.exports.format", { name: "MyHeritage" }),
  steps: [message("next.jobs.exports.myHeritageTool"), message("next.jobs.exports.myHeritageUpload")],
});
const familyTree = () => ({
  name: "FamilyTreeDNA",
  steps: [message("next.jobs.exports.familyTreeRequirements"), message("next.jobs.exports.familyTreeEligible")],
});
const livingDna = () => ({
  name: "Living DNA",
  steps: [message("next.jobs.exports.livingDnaRequirements"), message("next.jobs.exports.livingDnaConfirm")],
});
const rawData = (name: string) => ({
  name: message("next.jobs.exports.format", { name }),
  steps: [message("next.jobs.exports.thirdPartyTool", { name }), message("next.jobs.exports.layoutOnly", { name })],
});

export function exportDestination(file: SavedOutput): Destination | undefined {
  if (file.role === "combined_kit") return gedmatch();
  if (file.role !== "vendor_kit" || !file.format) return;
  // Use the canonical format recorded on this output, never its filename or the requested formats.
  const key = file.format.toLowerCase();
  if (/^myheritage_v[123]$/.test(key)) return { ...myHeritage(), format: `MyHeritage ${key.slice(-2)}` };
  if (/^ftdna_v[2-4]$/.test(key)) return { ...familyTree(), format: `Family Finder ${key.slice(-2)}` };
  if (/^ldna_v[12]$/.test(key)) return { ...livingDna(), format: `Living DNA ${key.slice(-2)}` };
  if (key === "23andme_v5") return { ...rawData("23andMe"), format: "23andMe v5" };
  if (key === "ancestry_v2ab") return { ...rawData("AncestryDNA"), format: "AncestryDNA v2" };
}
