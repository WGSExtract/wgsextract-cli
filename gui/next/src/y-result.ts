export type LineageSummary = { value: string; notice?: never } | { notice: string; href: string; value?: never };

export function yHaplogroupDisplay(value: string) {
  const match = /^([^()]+?\*)\s*\(x([^)]+)\)$/.exec(value.trim());
  const exclusions = match?.[2].split(",").map((part) => part.trim());
  const complete = exclusions?.length && exclusions.every((branch) => branch && !/…|\.{3}/.test(branch));
  const basal = /^(?:BT|CT|A)\*?$/i.test(match?.[1] ?? value.trim());
  return {
    label: match && complete && value.length > 56 ? `${match[1]} (excluding ${exclusions.length} subclades)` : value,
    exclusions: match && complete && value.length > 56 ? exclusions : undefined,
    basal,
  };
}
