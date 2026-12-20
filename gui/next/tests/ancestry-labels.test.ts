import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { ancestryRows } from "../src/guided/ancestry.ts";
import { message, setLocale, type Locale } from "../src/locale.ts";

const componentNames: Readonly<Record<string, string>> = {
  ancestry_k7_sub_saharan_african: "Sub-Saharan African",
  ancestry_k7_indigenous_american: "Indigenous American",
  ancestry_k7_central_and_south_asian: "Central and South Asian",
  ancestry_k7_east_asian: "East Asian",
  ancestry_k7_european: "European",
  ancestry_k7_middle_eastern: "Middle Eastern",
  ancestry_k7_oceanian: "Oceanian",
  ancestry_k12_southeast_asian: "Southeast Asian",
  ancestry_k12_northeast_asian: "Northeast Asian",
  ancestry_k12_west_african_senegambia: "West African (Senegambia)",
  ancestry_k12_west_central_and_east_african: "West-Central and East African",
  ancestry_k12_central_and_southern_african_forager: "Central and Southern African forager",
  ancestry_k12_indigenous_american_north_and_central: "Indigenous American (North and Central)",
  ancestry_k12_indigenous_american_amazonian: "Indigenous American (Amazonian)",
  ancestry_k12_south_asian: "South Asian",
  ancestry_k12_central_asian_and_iranian_plateau: "Central Asian and Iranian plateau",
  ancestry_k12_middle_eastern_and_mediterranean: "Middle Eastern and Mediterranean",
  ancestry_k12_northern_european: "Northern European",
  ancestry_k12_oceanian: "Oceanian",
};

test("#2891: every known K7 and K12 component has its canonical CLI display name", () => {
  const colours = readFileSync(new URL("../src/guided/ancestry-colours.ts", import.meta.url), "utf8");
  const knownKeys = [...colours.matchAll(/"(ancestry_k(?:7|12)_[a-z_]+)"/g)].map((match) => match[1]);
  assert.equal(knownKeys.length, 19);
  assert.deepEqual(knownKeys.sort(), Object.keys(componentNames).sort());
  for (const [key, name] of Object.entries(componentNames)) {
    assert.equal(ancestryRows({ [key]: 1 }, key.startsWith("ancestry_k7_") ? 7 : 12)[0]?.label, name, key);
  }
});

test("#2891: known component names use the active locale catalogue", () => {
  try {
    for (const locale of ["de", "fr", "pt-BR"] satisfies Locale[]) {
      setLocale(locale);
      for (const [key, english] of Object.entries(componentNames)) {
        const label = message(`next.guided.ancestry.component.${key.slice("ancestry_".length)}`);
        assert.notEqual(label, english, `${locale}: ${key}`);
        assert.ok(!label.startsWith("next."), `${locale}: ${key}`);
        assert.equal(ancestryRows({ [key]: 1 }, key.startsWith("ancestry_k7_") ? 7 : 12)[0]?.label, label);
      }
    }
  } finally {
    setLocale("en");
  }
});

test("#2891: German component names preserve adjective casing and hyphenation", () => {
  const germanNames = {
    ancestry_k7_indigenous_american: "Indigen-amerikanisch",
    ancestry_k12_indigenous_american_amazonian: "Indigen-amerikanisch (Amazonien)",
    ancestry_k12_indigenous_american_north_and_central: "Indigen-amerikanisch (Nord- und Mittelamerika)",
    ancestry_k12_west_central_and_east_african: "Westzentral- und ostafrikanisch",
    ancestry_k7_central_and_south_asian: "Zentral- und südasiatisch",
    ancestry_k7_sub_saharan_african: "Subsahara-afrikanisch",
  };
  try {
    setLocale("de");
    for (const [key, name] of Object.entries(germanNames)) {
      assert.equal(ancestryRows({ [key]: 1 }, key.startsWith("ancestry_k7_") ? 7 : 12)[0]?.label, name, key);
    }
  } finally {
    setLocale("en");
  }
});

test("#2891: unknown component fallback capitalises names but not internal minor words", () => {
  assert.equal(
    ancestryRows({ ancestry_k7_north_and_south_of_the_mountains: 1 }, 7)[0]?.label,
    "North and South of the Mountains"
  );
  assert.equal(ancestryRows({ ancestry_k12_the_people_of_a_plateau: 1 }, 12)[0]?.label, "The People of a Plateau");
  assert.equal(ancestryRows({ ancestry_regions_islands_in_the_ocean: 1 }, "regions")[0]?.label, "Islands in the Ocean");
});
