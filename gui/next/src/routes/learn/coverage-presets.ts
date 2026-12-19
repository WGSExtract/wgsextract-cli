export type CoveragePresetId = "wgs" | "exome" | "lowpass";

type CoveragePreset = {
  id: CoveragePresetId;
  labelKey: string;
  descriptionKey: string;
  illustrativeBreadth: number;
  bars: readonly number[];
};

// Decorative relative heights, not measurements used to calculate breadth.
export const coveragePresets = {
  wgs: {
    id: "wgs",
    labelKey: "next.ui.learn.coverage.wgs-label",
    descriptionKey: "next.ui.learn.coverage.wgs-description",
    illustrativeBreadth: 98,
    bars: [72, 78, 68, 82, 76, 74, 80, 70, 79, 75, 77, 81, 73, 78, 76, 71, 80, 74, 77, 75, 79, 72, 76, 74],
  },
  exome: {
    id: "exome",
    labelKey: "next.ui.learn.coverage.exome-label",
    descriptionKey: "next.ui.learn.coverage.exome-description",
    illustrativeBreadth: 2,
    bars: [0, 0, 88, 0, 0, 0, 92, 0, 0, 0, 0, 84, 0, 0, 0, 90, 0, 0, 0, 0, 86, 0, 0, 0],
  },
  lowpass: {
    id: "lowpass",
    labelKey: "next.ui.learn.coverage.lowpass-label",
    descriptionKey: "next.ui.learn.coverage.lowpass-description",
    illustrativeBreadth: 85,
    bars: [12, 18, 8, 15, 20, 0, 14, 10, 16, 12, 18, 0, 15, 12, 10, 19, 8, 14, 16, 11, 12, 0, 17, 13],
  },
} as const satisfies Record<CoveragePresetId, CoveragePreset>;
