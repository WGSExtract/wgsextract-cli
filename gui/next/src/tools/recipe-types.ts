export interface RecipeChoice {
  value: string;
  label: string;
  help?: string;
  disabled?: boolean;
}

export interface RecipeField {
  name: string;
  label?: string;
  help?: string;
  control?: "segments" | "select" | "switch" | "checklist" | "ordered" | "suggest";
  inline?: boolean;
  matrix?: "microarray";
  choices?: readonly RecipeChoice[];
  finalExport?: RecipeChoice;
  unset?: string;
  editList?: string;
  reorder?: boolean;
}

export interface Recipe {
  rows: readonly (string | RecipeField)[];
  title?: string;
  more?: string;
  dryRun?: boolean;
  sourceRoles?: Readonly<Record<string, string>>;
  wholeRegion?: boolean;
  bedScope?: boolean;
  singleRegion?: boolean;
  action: string;
  output: string;
  lesson: string;
  topic?: "files" | "reference" | "variants" | "health" | "ancestry" | "sequencing" | "privacy";
  summary: string;
  caveat?: string;
  externalLink?: { href: string; label: string; intro?: string };
}

export const choice = (value: string, label: string, help?: string): RecipeChoice => ({ value, label, help });
export const segments = (
  name: string,
  label: string,
  choices?: readonly RecipeChoice[],
  help?: string
): RecipeField => ({
  name,
  label,
  choices,
  help,
  control: "segments",
});
export const toggle = (name: string, label: string, help?: string): RecipeField => ({
  name,
  label,
  help,
  control: "switch",
});
export const field = (name: string, label: string, help?: string): RecipeField => ({ name, label, help });
