import type { SavedOutput } from "../jobs/api.ts";

const gedmatch = {
  name: "GEDmatch", format: "CombinedKit", steps: [
    "Sign in at gedmatch.com and review the site’s privacy and kit visibility choices.",
    "In the DNA upload area, choose the generic upload option. Check that the site accepts the file as saved before selecting it.",
  ],
};
const myHeritage = {
  name: "MyHeritage format", steps: [
    "Use this file in a tool that explicitly accepts the matching MyHeritage chip version.",
    "A MyHeritage-format file does not make it eligible for upload to MyHeritage. Check the service’s current rules before sharing.",
  ],
};
const familyTree = {
  name: "FamilyTreeDNA", steps: [
    "At familytreedna.com, review the Family Finder autosomal transfer requirements and supported formats.",
    "Transfer only if your kit and the file format are eligible. Otherwise, use it in a tool that specifically supports this layout.",
  ],
};
const livingDna = {
  name: "Living DNA", steps: [
    "At livingdna.com, check the raw DNA upload requirements for your account.",
    "Use this file only if the destination confirms it accepts this Living DNA format.",
  ],
};
const rawData = (name: string) => ({
  name: `${name} format`, steps: [
    `Select this file in a third-party tool that explicitly accepts this ${name} format.`,
    `This is a compatible file layout, not a way to upload results to ${name}.`,
  ],
});
const ancestry = rawData("AncestryDNA");
const twentyThree = rawData("23andMe");

export function exportDestination(file: SavedOutput) {
  if (file.role === "combined_kit") return gedmatch;
  if (file.role !== "vendor_kit" || !file.format) return;
  // Use the canonical format recorded on this output, never its filename or the requested formats.
  const key = file.format.toLowerCase();
  if (/^myheritage_v[123]$/.test(key)) return { ...myHeritage, format: `MyHeritage ${key.slice(-2)}` };
  if (/^ftdna_v[2-4]$/.test(key)) return { ...familyTree, format: `Family Finder ${key.slice(-2)}` };
  if (/^ldna_v[12]$/.test(key)) return { ...livingDna, format: `Living DNA ${key.slice(-2)}` };
  if (key === "23andme_v5") return { ...twentyThree, format: "23andMe v5" };
  if (key === "ancestry_v2ab") return { ...ancestry, format: "AncestryDNA v2" };
}
