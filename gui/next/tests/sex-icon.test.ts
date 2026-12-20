import assert from "node:assert/strict";
import test from "node:test";
import { sexIconName } from "../src/components/sex-icon.ts";

test("#2887: sex values select matching icons without guessing other values", () => {
  assert.equal(sexIconName("Male"), "mars");
  assert.equal(sexIconName("Female"), "venus");
  assert.equal(sexIconName(" male "), "mars");
  assert.equal(sexIconName("female"), "venus");
  for (const value of [undefined, "", "Unknown", "Ambiguous", "Other", "Male/Female", "XXY"]) {
    assert.equal(sexIconName(value), undefined, `No icon for ${String(value)}`);
  }
});
