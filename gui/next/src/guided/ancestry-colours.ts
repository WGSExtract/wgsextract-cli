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

// The regional view (ancestry-regions-1): one hue family per gnomAD region,
// each region a distinct shade of it.
const regionalFamilies: Record<keyof typeof series, string[]> = {
  AFR: [
    "nigerian",
    "senegambian",
    "sierra_leonean",
    "east_and_southern_african_bantu_speaking",
    "central_african_rainforest_forager",
    "southern_african_khoe_san",
  ],
  MID: ["levantine", "north_african", "arabian_bedouin"],
  EUR: [
    "western_european",
    "british_and_irish",
    "finnish",
    "eastern_european",
    "iberian",
    "basque",
    "italian",
    "sardinian",
    "north_caucasian",
  ],
  CSA: [
    "punjabi_and_sindhi",
    "gujarati",
    "south_indian",
    "bengali",
    "pashtun_and_burusho",
    "kalash",
    "baloch_and_brahui",
  ],
  EAS: [
    "northern_han_chinese",
    "japanese",
    "southern_han_chinese",
    "vietnamese_and_cambodian",
    "dai",
    "southwest_chinese_highland",
    "mongolic_and_tungusic",
    "siberian_yakut",
  ],
  AMR: ["indigenous_north_and_central_american", "indigenous_amazonian"],
  OCE: ["papuan", "melanesian_bougainville"],
};
const regional = new Map<string, readonly [keyof typeof series, number]>(
  Object.entries(regionalFamilies).flatMap(([region, names]) =>
    names.map((name, i) => {
      // 100%, 84%, 68%, ... of the family hue mixed into the shade ink.
      const basePercent = 100 - Math.round((i * 64) / Math.max(names.length - 1, 1));
      return [`ancestry_regions_${name}`, [region as keyof typeof series, basePercent]] as const;
    })
  )
);

export function ancestryColour(key: string): string {
  const shade = regional.get(key);
  if (shade) {
    const [region, basePercent] = shade;
    const base = series[region];
    return basePercent === 100 ? base : `color-mix(in oklab, ${base} ${basePercent}%, var(--v2-ancestry-shade-ink))`;
  }
  const component = regions.get(key);
  if (!component) return "var(--v2-ancestry-unknown)";
  const [region, basePercent] = component;
  const base = series[region];
  return basePercent ? `color-mix(in oklab, ${base} ${basePercent}%, var(--v2-ancestry-shade-ink))` : base;
}
