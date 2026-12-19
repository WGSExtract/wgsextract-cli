import assert from "node:assert/strict";
import test from "node:test";
import { coveragePresets } from "../src/routes/learn/coverage-presets.ts";
import { message } from "../src/locale.ts";

test("Learn coverage presets distinguish genome-wide depth from target depth", () => {
  assert.deepEqual(Object.keys(coveragePresets), ["wgs", "exome", "lowpass"]);
  assert.deepEqual(
    Object.values(coveragePresets).map((preset) => preset.illustrativeBreadth),
    [98, 2, 85]
  );
  assert.deepEqual(
    Object.values(coveragePresets).map((preset) => message(preset.labelKey)),
    ["30× WGS", "30× exome", "2× low-pass WGS"]
  );
  assert.match(message(coveragePresets.wgs.descriptionKey), /30 reads across the genome/);
  assert.match(message(coveragePresets.exome.descriptionKey), /over those targets, not the whole genome/);
  assert.match(message(coveragePresets.lowpass.descriptionKey), /Some positions have no reads/);
});

for (const preset of Object.values(coveragePresets)) {
  test(`Learn coverage ${preset.id} has 24 decorative columns and translated labels`, () => {
    assert.equal(preset.bars.length, 24);
    assert.ok(preset.bars.every((height) => height >= 0 && height <= 100));
    assert.notEqual(message(preset.labelKey), preset.labelKey);
    assert.notEqual(message(preset.descriptionKey), preset.descriptionKey);
  });
}

test("Learn coverage drawings contrast broad/deep, narrow/deep and broad/shallow support", () => {
  const deep = (bars: readonly number[]) => bars.filter((height) => height > 50).length;
  const covered = (bars: readonly number[]) => bars.filter((height) => height > 0).length;
  assert.equal(deep(coveragePresets.wgs.bars), 24);
  assert.equal(deep(coveragePresets.exome.bars), 5);
  assert.equal(deep(coveragePresets.lowpass.bars), 0);
  assert.ok(covered(coveragePresets.lowpass.bars) > covered(coveragePresets.exome.bars));
});
