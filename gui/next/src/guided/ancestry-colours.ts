const series = {
  AFR: "var(--v2-s5)",
  AMR: "var(--v2-s2)",
  CSA: "var(--v2-s3)",
  EAS: "var(--v2-s7)",
  EUR: "var(--v2-s1)",
  MID: "var(--v2-s4)",
  OCE: "var(--v2-s6)",
} as const;

// The `region` field in ancestry-ref-1's component metadata gives the
// regional hue family. K=7 and K=12 are separate fits, not additive splits.
const regions = new Map<string, [region: keyof typeof series, basePercent?: 75 | 55]>([
  ["ancestry_k7_sub_saharan_african", ["AFR"]],
  ["ancestry_k7_indigenous_american", ["AMR"]],
  ["ancestry_k7_central_and_south_asian", ["CSA"]],
  ["ancestry_k7_east_asian", ["EAS"]],
  ["ancestry_k7_european", ["EUR"]],
  ["ancestry_k7_middle_eastern", ["MID"]],
  ["ancestry_k7_oceanian", ["OCE"]],
  ["ancestry_k12_west_central_and_east_african", ["AFR"]],
  ["ancestry_k12_west_african_senegambia", ["AFR", 75]],
  ["ancestry_k12_central_and_southern_african_forager", ["AFR", 55]],
  ["ancestry_k12_indigenous_american_north_and_central", ["AMR"]],
  ["ancestry_k12_indigenous_american_amazonian", ["AMR", 75]],
  ["ancestry_k12_south_asian", ["CSA"]],
  ["ancestry_k12_central_asian_and_iranian_plateau", ["CSA", 75]],
  ["ancestry_k12_southeast_asian", ["EAS"]],
  ["ancestry_k12_northeast_asian", ["EAS", 75]],
  ["ancestry_k12_northern_european", ["EUR"]],
  ["ancestry_k12_middle_eastern_and_mediterranean", ["MID"]],
  ["ancestry_k12_oceanian", ["OCE"]],
]);

export function ancestryColour(key: string): string {
  const component = regions.get(key);
  if (!component) return "var(--v2-ancestry-unknown)";
  const [region, basePercent] = component;
  const base = series[region];
  return basePercent ? `color-mix(in oklab, ${base} ${basePercent}%, var(--v2-ancestry-shade-ink))` : base;
}
